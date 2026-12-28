"""
GeomLateral - Lateral structures and SA/2D connections for HEC-RAS geometry files

This module provides functionality for reading lateral weir structures and
storage area / 2D area connections from HEC-RAS plain text geometry files (.g##).

All methods are static and designed to be used without instantiation.

List of Functions:
- get_lateral_structures() - List all lateral weir structures
- get_weir_profile() - Read station/elevation profile for lateral weir
- get_connections() - List all SA/2D area connections
- get_connection_line_coords() - Read polyline XY coords for connection
- get_connection_profile() - Read dam/weir crest profile for connection
- set_connection_profile() - Write dam/weir crest profile for connection
- set_connection() - Create or replace a SA/2D connection block
- get_connection_gates() - Read gate definitions for connection
- set_connection_gates() - Write gate definitions for connection
- delete_connection() - Remove a connection block
- set_connection_profile_from_terrain() - Sample terrain and write profile
- get_bridge_data() - Read all bridge sub-records for a connection
- get_bridge_deck() - Read deck geometry for bridge connection
- get_bridge_piers() - Read pier definitions for bridge connection
- get_bridge_xs() - Read bridge cross-section
- get_bridge_approach_xs() - Read approach cross-section
- set_bridge_deck() - Write deck geometry for bridge connection
- set_bridge_piers() - Write pier definitions for bridge connection
- set_bridge_xs() - Write bridge cross-section
- set_bridge_approach_xs() - Write approach cross-section
- set_bridge_coefficients() - Write bridge hydraulic coefficients

Example Usage:
    >>> from ras_commander import GeomLateral
    >>> from pathlib import Path
    >>>
    >>> # List all lateral structures
    >>> geom_file = Path("model.g01")
    >>> laterals_df = GeomLateral.get_lateral_structures(geom_file)
    >>> print(f"Found {len(laterals_df)} lateral structures")
    >>>
    >>> # List SA/2D connections
    >>> connections_df = GeomLateral.get_connections(geom_file)
    >>> print(connections_df)
"""

import math
import re
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Sequence, Tuple, Union

import pandas as pd

if TYPE_CHECKING:
    from geopandas import GeoDataFrame
    from shapely.geometry.base import BaseGeometry

from .._ras_text import _replace_ras_bytes, _write_ras_text
from ..Decorators import log_call
from ..LoggingConfig import get_logger
from .GeomBridge import GeomBridge
from .GeomCrossSection import GeomCrossSection
from .GeomCulvert import GeomCulvert
from .GeomNetwork import GeomNetwork
from .GeomParser import GeomParser
from .GeomStorage import GeomStorage

logger = get_logger(__name__)


class GeomLateral:
    """
    Operations for lateral structures and SA/2D connections in geometry files.

    All methods are static and designed to be used without instantiation.
    """

    # HEC-RAS format constants
    FIXED_WIDTH_COLUMN = 8      # Character width for numeric data in geometry files
    VALUES_PER_LINE = 10        # Number of values per line in fixed-width format
    DEFAULT_SEARCH_RANGE = 100  # Lines to search for keywords after structure header

    CONNECTION_HEADER_KEYWORDS = ("Connection", "SA/2D Area Conn")
    CONNECTION_HEADER_PREFIXES = tuple(f"{keyword}=" for keyword in CONNECTION_HEADER_KEYWORDS)
    CONNECTION_PROFILE_KEYWORDS = ("Conn Weir SE", "#Conn Weir Sta/Elev")
    CONNECTION_BLOCK_TERMINATORS = (
        "Connection=",
        "SA/2D Area Conn=",
        "Storage Area=",
        "River Reach=",
        "Junct Name=",
        "Lat Struct=",
        "Weir Embankment=",
        "Pump Station=",
        "BC Line Name=",
        "Reference Line Name=",
        "Reference Point Name=",
        "IC Point Name=",
        "LCMann Time=",
        "Chan Stop Cuts=",
        "Observed WS=",
    )

    # "Conn BR:" records in the order HEC-RAS writes them.
    BRIDGE_DECK_RECORD = "Deck Dist Width WeirC"
    BRIDGE_PIER_RECORD = "Pier Skew, UpSta & Num, DnSta & Num="
    BRIDGE_PIER_VECTORS = (
        'UpstreamWidths', 'UpstreamElevations', 'DownstreamWidths', 'DownstreamElevations',
    )
    BRIDGE_RECORD_ORDER = (
        "Bridge=", BRIDGE_DECK_RECORD,
        "BR SE=1,", "BR Bank Stations=1,", "BR Mann=1,",
        "BR SE=2,", "BR Bank Stations=2,", "BR Mann=2,",
        BRIDGE_PIER_RECORD, "BR Coef=", "BR Skew=",
        "XS SE=1,", "XS Bank Stations=1,", "XS Mann=1,",
        "XS SE=2,", "XS Bank Stations=2,", "XS Mann=2,",
    )

    CONNECTION_DATA_COLUMNS = [
        "Name",
        "Type",
        "From",
        "To",
        "NumPoints",
        "Header",
        "RawName",
        "CenterX",
        "CenterY",
        "LinePoints",
        "Conn Routing Type",
        "HasGate",
        "HasCulvert",
        "StartLine",
        "EndLine",
        "RawBlock",
        "LineCoordinates",
        "CrestProfile",
        "WeirWidth",
        "WeirCoefficient",
        "Culverts",
        "Gates",
        "Breach",
        "TerrainProfile",
        "DefaultsUsed",
        "EmptyRecords",
        "UnknownRecords",
        "ParseIssues",
    ]

    @staticmethod
    @log_call
    def get_connection_data(geom_file: Union[str, Path]) -> pd.DataFrame:
        """Read complete connection records with an authoritative lossless block.

        Physical tables are nested DataFrames, not flattened scalar columns.
        Breach and UnknownRecords contain undecoded native record strings;
        these records are preserved, not represented as fully decoded physics.
        DefaultsUsed lists the fields explicitly defaulted by set_connection.
        Missing optional profiles are empty Station/Elevation DataFrames.
        EmptyRecords preserves recognized zero-count profile records and the
        metadata of a completely empty native bridge skeleton as raw strings.
        RawBlock preserves original line endings and undecodable source bytes
        using UTF-8 surrogateescape and is authoritative for writing.

        Args:
            geom_file: Plain-text geometry path as str or Path.

        Returns:
            DataFrame with CONNECTION_DATA_COLUMNS, including nested physical
            tables and ParseIssues for records that cannot be fully decoded.

        Raises:
            FileNotFoundError: The geometry file does not exist.
            OSError: The geometry file cannot be read.
        """
        geom_file = Path(geom_file)
        with geom_file.open(
            "r", encoding="utf-8", errors="surrogateescape", newline=""
        ) as stream:
            lines = stream.readlines()
        metadata = GeomLateral.get_connections(geom_file)
        rows = []
        known = {
            "Connection",
            "SA/2D Area Conn",
            "Connection Desc",
            "Connection Line",
            "Connection Last Edited Time",
            "Conn Near Repeats",
            "Conn Protection Radius",
            "Connection Up SA",
            "Connection Dn SA",
            "From Storage Area",
            "To Storage Area",
            "From 2D Area",
            "To 2D Area",
            "Conn Routing Type",
            "Conn Use RC Family",
            "Conn OverFlow Method 2D",
            "Conn Weir WD",
            "Conn Weir Coef",
            "Conn Weir Is Ogee",
            "Conn Simple Spill Pos Coef",
            "Conn Simple Spill Neg Coef",
            "Conn Weir SE",
            "#Conn Weir Sta/Elev",
            "Conn Outlet Rating Curve",
            "Conn Terrain SE",
            "#Conn Terrain Sta/Elev",
        }
        for index, (_, _, block, header) in enumerate(
            GeomLateral._iter_connection_blocks(lines)
        ):
            row = metadata.iloc[index].to_dict()
            row.update(header)
            row["RawBlock"] = "".join(block)
            row["ParseIssues"] = []
            name = header["Name"]
            if not name or metadata["Name"].duplicated(keep=False).iloc[index]:
                row["ParseIssues"].append("CONNECTION_NAME_INVALID_OR_DUPLICATED")
            row["LineCoordinates"] = pd.DataFrame(columns=["X", "Y"])
            if pd.notna(row["LinePoints"]) and row["LinePoints"] > 0:
                try:
                    row["LineCoordinates"] = GeomLateral.get_connection_line_coords(
                        geom_file, name
                    )
                    if len(row["LineCoordinates"]) != row["LinePoints"]:
                        row["ParseIssues"].append("INCOMPLETE_LINE_COORDINATES")
                except (ValueError, IOError) as error:
                    row["ParseIssues"].append(f"LINE_COORDINATES: {error}")
            row["CrestProfile"] = pd.DataFrame(columns=["Station", "Elevation"])
            if row["NumPoints"]:
                try:
                    row["CrestProfile"] = GeomLateral.get_connection_profile(
                        geom_file, name
                    )
                    if len(row["CrestProfile"]) != row["NumPoints"]:
                        row["ParseIssues"].append("INCOMPLETE_CREST_PROFILE")
                except (ValueError, IOError) as error:
                    row["ParseIssues"].append(f"CREST_PROFILE: {error}")
            if len(row["CrestProfile"]) < 2:
                row["ParseIssues"].append("CREST_PROFILE_MISSING_OR_INCOMPLETE")
            row["WeirWidth"] = None
            row["WeirCoefficient"] = None
            row["TerrainProfile"] = pd.DataFrame(columns=["Station", "Elevation"])
            row["Breach"] = []
            row["DefaultsUsed"] = []
            empty_indices = GeomLateral._empty_connection_record_indices(block)
            row["EmptyRecords"] = [block[i] for i in sorted(empty_indices)]
            row["UnknownRecords"] = []
            for bi, line in enumerate(block):
                keyword, _, value = line.partition("=")
                if keyword == "Conn Weir WD":
                    row["WeirWidth"] = GeomLateral._parse_optional_float(value)
                elif keyword == "Conn Weir Coef":
                    row["WeirCoefficient"] = GeomLateral._parse_optional_float(value)
                elif keyword in ("Conn Terrain SE", "#Conn Terrain Sta/Elev"):
                    try:
                        count = int(value.strip())
                        row["TerrainProfile"] = GeomLateral._parse_paired_data(
                            block, bi + 1, count
                        )
                        if len(row["TerrainProfile"]) != count:
                            row["ParseIssues"].append("INCOMPLETE_TERRAIN_PROFILE")
                    except (ValueError, IOError) as error:
                        row["ParseIssues"].append(f"TERRAIN_PROFILE: {error}")
                elif keyword == "Connection Desc" and value.startswith(
                    "ras-commander DefaultsUsed:"
                ):
                    row["DefaultsUsed"] = [
                        v for v in value.strip().split(":", 1)[1].split(";") if v
                    ]
                if "breach" in keyword.lower():
                    row["Breach"].append(line)
                if (
                    (
                        "=" in line and keyword not in known
                        or line.lstrip().startswith("Conn BR:")
                    )
                    and bi not in empty_indices
                ):
                    row["UnknownRecords"].append(line)
            row["Culverts"] = pd.DataFrame()
            row["Gates"] = pd.DataFrame()
            try:
                row["Culverts"] = GeomLateral.get_connection_culverts(geom_file, name)
                if row["HasGate"]:
                    row["Gates"] = GeomLateral.get_connection_gates(geom_file, name)
            except (ValueError, IOError, OverflowError) as error:
                row["ParseIssues"].append(f"PHYSICAL_RECORDS: {error}")
            rows.append(row)
        # Object dtype avoids Arrow string coercion rejecting surrogateescaped
        # vendor bytes; RawBlock must remain a reversible Python string.
        result = pd.DataFrame(
            rows, columns=GeomLateral.CONNECTION_DATA_COLUMNS, dtype=object
        )
        return result

    @staticmethod
    def _empty_connection_record_indices(
        block: list[str], *, allow_extended_support: bool = False,
    ) -> set[int]:
        """Recognize explicit zero counts, never missing or undecoded support."""
        empty = set()
        profile_keys = {
            f"Conn BR: {prefix} {table}"
            for prefix in ("BR", "XS")
            for table in ("SE", "Mann")
        }
        for i, line in enumerate(block):
            keyword, separator, value = line.strip().partition("=")
            fields = [v.strip() for v in value.split(",")]
            if not separator:
                continue
            zero = keyword == "Connection Centerline Profile" and fields == ["0"]
            zero = zero or (
                keyword in profile_keys
                and len(fields) == 2
                and fields[0] in ("1", "2")
                and fields[1] == "0"
            )
            # A zero count followed by unlabelled payload is contradictory.
            following = next((v.strip() for v in block[i + 1 :] if v.strip()), "")
            if zero and (
                not following or "=" in following or following.startswith("Conn BR:")
            ):
                empty.add(i)

        bridge_indices = [
            i for i, line in enumerate(block) if line.lstrip().startswith("Conn BR:")
        ]
        if not bridge_indices:
            return empty
        start, end = bridge_indices[0], bridge_indices[-1] + 1
        indices = [i for i in range(start, end) if block[i].strip()]
        native = [block[i].strip() for i in indices]
        skeleton = [v.strip() for v in GeomLateral._build_empty_bridge_skeleton()]
        if len(native) != len(skeleton):
            return empty
        # Known scalar metadata is recognized only with the complete empty
        # deck/BR/XS structure. Unknown variants and populated tables fail closed.
        for position, (line, expected) in enumerate(zip(native, skeleton)):
            key, separator, value = line.partition("=")
            expected_key = expected.partition("=")[0]
            if position == 2:
                fields = [v.strip() for v in line.split(",")]
                if len(fields) != 14 or fields[4:6] != ["0", "0"]:
                    return empty
            elif key != expected_key or separator != expected.partition("=")[1]:
                return empty
            elif position == 0:
                fields = [v.strip() for v in value.split(",")]
                if fields not in (
                    ["-1", "0", "-1", "-1", "0"],
                    ["0", "0", "0", "0", "0", "0.3", "0.5"],
                ) and not (
                    allow_extended_support
                    and fields == ["-1", "0", "-1", "-1", "0", "0.3", "0.5"]
                ):
                    return empty
            elif position == 9:
                fields = [v.strip() for v in value.split(",")]
                if len(fields) != 10:
                    return empty
            else:
                if line != expected:
                    return empty
                if key in profile_keys and indices[position] not in empty:
                    return empty
                continue
            try:
                if any(v and not math.isfinite(float(v)) for v in fields):
                    return empty
            except ValueError:
                return empty
        empty.update(indices)
        return empty

    @staticmethod
    def _connection_values_equal(left, right) -> bool:
        if isinstance(left, pd.DataFrame) and isinstance(right, pd.DataFrame):
            return left.equals(right)
        if isinstance(left, list) and isinstance(right, list):
            return left == right
        if left is None or right is None:
            return (left is None and right is None) or (
                pd.isna(left) and pd.isna(right)
            )
        if isinstance(left, (str, bool)):
            return left == right
        if pd.isna(left) and pd.isna(right):
            return True
        return left == right

    @staticmethod
    @log_call
    def write_connection_data(
        geom_file: Union[str, Path],
        connections_df: pd.DataFrame,
        *,
        create_backup: bool = True,
    ) -> Optional[Path]:
        """Replace the connection inventory while preserving unrelated text.

        Omitted rows remove their connection. Edits to existing blocks update
        their native last-edited record. RawBlock is authoritative for validation.
        Each supplied decoded column must agree with it, except for StartLine
        and EndLine. Use the focused connection setters for edits to physical
        inputs, then read the updated inventory. Validation precedes
        backup creation. Return the existing geometry backup convention.

        Args:
            geom_file: Target plain-text geometry path as str or Path.
            connections_df: Complete replacement inventory. Name and RawBlock
                are required; other decoded columns, when supplied, are checked.
            create_backup: Create a geometry backup before atomic replacement.

        Returns:
            Backup path, or None when create_backup=False.

        Raises:
            FileNotFoundError: Target geometry does not exist.
            TypeError: connections_df is not a DataFrame.
            ValueError: Names, blocks or decoded columns disagree or duplicate.
            OSError: The backup or atomic write fails.
        """
        geom_file = Path(geom_file)
        if not isinstance(connections_df, pd.DataFrame):
            raise TypeError("connections_df must be a DataFrame")
        if not {"Name", "RawBlock"} <= set(connections_df):
            raise ValueError("connections_df requires Name and RawBlock")
        if connections_df["Name"].duplicated().any():
            raise ValueError("Connection names must be unique")
        source = geom_file.read_bytes().decode("utf-8", errors="surrogateescape")
        lines = source.splitlines(keepends=True)
        blocks = list(GeomLateral._iter_connection_blocks(lines))
        original_names = {b[3]["Name"] for b in blocks}
        replacements = {}
        for row in connections_df.to_dict("records"):
            raw = row["RawBlock"]
            if not isinstance(raw, str) or not raw:
                raise ValueError("RawBlock must be a non-empty string")
            parsed = list(
                GeomLateral._iter_connection_blocks(raw.splitlines(keepends=True))
            )
            if (
                len(parsed) != 1
                or parsed[0][0] != 0
                or parsed[0][1] != len(raw.splitlines())
            ):
                raise ValueError("RawBlock must contain exactly one connection block")
            if parsed[0][3]["Name"] != row["Name"]:
                raise ValueError("Name does not agree with RawBlock")
            replacements[row["Name"]] = raw
        # Preserve source positions and unrelated records, then append new rows.
        pieces = []
        edited_names = set()
        cursor = 0
        for start, end, original_block, header in blocks:
            pieces.extend(lines[cursor:start])
            name = header["Name"]
            if name in replacements:
                replacement = replacements[name]
                pieces.append(replacement)
                if replacement.splitlines() != "".join(original_block).splitlines():
                    edited_names.add(name)
            cursor = end
        pieces.extend(lines[cursor:])
        additions = [replacements[n] for n in replacements if n not in original_names]
        if additions:
            pieces = "".join(pieces).splitlines(keepends=True)
            insert_at = GeomLateral._connection_insert_index(pieces)
            pieces[insert_at:insert_at] = additions
        proposed = "".join(pieces)
        # Reuse native readers to verify metadata and nested physical tables.
        with tempfile.TemporaryDirectory(prefix="ras_connection_validate_") as folder:
            candidate = Path(folder) / geom_file.name
            candidate.write_bytes(proposed.encode("utf-8", errors="surrogateescape"))
            decoded = GeomLateral.get_connection_data(candidate).set_index("Name")
            if set(decoded.index) != set(replacements) or len(decoded) != len(
                replacements
            ):
                raise ValueError(
                    "RawBlock boundaries do not reproduce the requested inventory"
                )
            for row in connections_df.to_dict("records"):
                for column in connections_df.columns:
                    if column in ("Name", "StartLine", "EndLine"):
                        continue
                    if column not in decoded.columns:
                        raise ValueError(f"Unsupported connection column: {column}")
                    if not GeomLateral._connection_values_equal(
                        row[column], decoded.at[row["Name"], column]
                    ):
                        raise ValueError(
                            f"{row['Name']}: {column} does not agree with RawBlock"
                        )
        if edited_names:
            updated = proposed.splitlines(keepends=True)
            edited_starts = [
                start for start, _, _, header in GeomLateral._iter_connection_blocks(updated)
                if header["Name"] in edited_names
            ]
            for start in reversed(edited_starts):
                GeomLateral._stamp_connection(updated, start)
            proposed = "".join(updated)
        backup = GeomParser.create_backup(geom_file) if create_backup else None
        # safe_write_geometry normalizes mixed newlines; this exact-byte writer
        # deliberately preserves every retained raw record and unrelated byte.
        with tempfile.NamedTemporaryFile(
            dir=geom_file.parent,
            prefix=geom_file.name + ".",
            suffix=".tmp",
            delete=False,
        ) as stream:
            temporary = Path(stream.name)
            stream.write(proposed.encode("utf-8", errors="surrogateescape"))
        try:
            temporary.replace(geom_file)
        finally:
            temporary.unlink(missing_ok=True)
        return backup

    @staticmethod
    @log_call
    def remap_connection_areas(
        geom_file: str | Path,
        area_name_map: dict[str, str],
    ) -> pd.DataFrame:
        """Return connection records with explicit endpoint-name replacements.

        Reads the source without mutation. Only recognized From/To area records
        are changed; native physical/control records and coordinates remain exact.
        The returned Name/RawBlock DataFrame can be filtered and passed to
        write_connection_data on an attempt-owned clone. No units or CRS change.
        This name mapping does not establish native attachment or hydraulic
        equivalence; those require fresh preprocessing and separate checks.

        Parameters:
            geom_file: Plain-text geometry path, as str or Path.
            area_name_map: Explicit old-to-new storage/2D area names. Names must
                be nonempty strings without newlines, commas or equals signs.

        Returns:
            pd.DataFrame: Name and authoritative RawBlock columns, source order.

        Raises:
            FileNotFoundError: Source geometry is missing.
            ValueError: Mapping names or source endpoint records are ambiguous.
        """
        if not isinstance(area_name_map, dict) or any(
            not isinstance(name, str) or not name.strip() or any(c in name for c in '\r\n,=')
            for pair in area_name_map.items() for name in pair
        ):
            raise ValueError("area_name_map requires nonempty unambiguous area names")
        records = GeomLateral.get_connection_data(geom_file)
        result = []
        prefixes = ('From Storage Area=', 'To Storage Area=', 'From 2D Area=',
                    'To 2D Area=', 'Connection Up SA=', 'Connection Dn SA=')
        for row in records.itertuples():
            lines = row.RawBlock.splitlines(keepends=True)
            counts = {'up': 0, 'down': 0}
            for index, line in enumerate(lines):
                if not line.startswith(prefixes):
                    continue
                key, value = line.split('=', 1)
                side = 'up' if key.startswith(('From', 'Connection Up')) else 'down'
                counts[side] += 1
                old = value.strip()
                if old in area_name_map:
                    leading = value[:len(value) - len(value.lstrip())]
                    trailing = value[len(value.rstrip()):]
                    lines[index] = key + '=' + leading + area_name_map[old] + trailing
            if any(count != 1 for count in counts.values()):
                raise ValueError(f"{row.Name}: endpoint area records are ambiguous")
            result.append({'Name': row.Name, 'RawBlock': ''.join(lines)})
        return pd.DataFrame(result, columns=['Name', 'RawBlock'])

    @staticmethod
    @log_call
    def classify_connections(
        geom_file: Union[str, Path],
        child_boundary: "BaseGeometry",
        *,
        retained_area_names: Optional[Sequence[str]] = None,
        tolerance: float = 0,
        allow_extended_support: bool = False,
    ) -> "GeoDataFrame":
        """Classify full physical support as keep/drop/block, without mutation.

        geometry is the union of the width-buffered crest and width-buffered
        explicit culvert barrels. Gates, undecoded records, bridges and breaches
        have unverified support and fail closed. Positive tolerance supplies an
        external separation guard: disjoint support near the child blocks with
        CONNECTION_NEAR_CHILD_BOUNDARY. Containment remains exact; tolerance
        never permits physical crossings. Coordinates and widths use model units.

        Args:
            geom_file: Plain-text geometry path as str or Path.
            child_boundary: Valid Polygon or MultiPolygon in model coordinates.
            retained_area_names: Names preserved in the child, or None for all
                source areas. Both named endpoints must remain.
            tolerance: Finite nonnegative external separation guard in model
                units; never expands the child's containment boundary.
            allow_extended_support: Explicitly accept complete gate opening GIS
                support, cell-size metadata and the additional verified empty
                bridge template. Defaults to False, preserving existing decisions
                and the six-column return shape. Other unknown support blocks.

        Returns:
            GeoDataFrame with Name, From, To, action, reason and geometry.
            Unverified extent produces block; verified disjoint support drop;
            complete containment with retained endpoints keep.
            With allow_extended_support=True, gate_group_count is added before
            geometry and counts verified gate groups. Gate GIS lines are buffered
            by half their positive finite opening widths; dimensions and opening
            counts/stations must be complete. No native attachment is established.

        Raises:
            FileNotFoundError: Geometry file does not exist.
            ValueError: Boundary or tolerance is invalid.
        """
        import geopandas as gpd
        from shapely.geometry import LineString
        from shapely.ops import unary_union

        if not math.isfinite(float(tolerance)) or tolerance < 0:
            raise ValueError("tolerance must be finite and nonnegative")
        if (
            child_boundary is None
            or child_boundary.is_empty
            or not child_boundary.is_valid
            or child_boundary.geom_type not in ("Polygon", "MultiPolygon")
        ):
            raise ValueError("child_boundary must be a non-empty valid polygon")
        geom_file = Path(geom_file)
        area_names = set(
            GeomLateral._storage_area_type_map(
                geom_file.read_text(
                    encoding="utf-8", errors="surrogateescape"
                ).splitlines(True)
            )
        )
        retained = (
            area_names if retained_area_names is None else set(retained_area_names)
        )
        rows = []
        for data in GeomLateral.get_connection_data(geom_file).to_dict("records"):
            support = None
            reason = None
            coords = data["LineCoordinates"]
            width = data["WeirWidth"]
            coefficient = data["WeirCoefficient"]
            if (
                len(coords) < 2
                or width is None
                or not math.isfinite(width)
                or width <= 0
            ):
                reason = "CONNECTION_SPATIAL_EXTENT_UNVERIFIED"
            elif not all(
                math.isfinite(float(v)) for v in coords[["X", "Y"]].to_numpy().flatten()
            ):
                reason = "CONNECTION_SPATIAL_EXTENT_UNVERIFIED"
            else:
                line = LineString(coords[["X", "Y"]].to_numpy())
                if line.length <= 0:
                    reason = "CONNECTION_SPATIAL_EXTENT_UNVERIFIED"
                else:
                    footprints = [line.buffer(width / 2)]
                    culverts = data["Culverts"]
                    if data["HasCulvert"] and culverts.empty:
                        reason = "CONNECTION_SPATIAL_EXTENT_UNVERIFIED"
                    for barrel in culverts.to_dict("records"):
                        fields = ["us_x", "us_y", "ds_x", "ds_y", "Span", "Length"]
                        # These shapes store one dimension, so Rise may be blank.
                        if barrel.get("Shape") not in (
                            GeomCulvert.CIRCULAR_SHAPE,
                            GeomCulvert.SEMI_CIRCLE_SHAPE,
                        ):
                            fields.append("Rise")
                        values = [barrel.get(k) for k in fields]
                        if any(
                            v is None or not math.isfinite(v) for v in values
                        ) or any(v <= 0 for v in values[4:]):
                            reason = "CONNECTION_SPATIAL_EXTENT_UNVERIFIED"
                            continue
                        segment = LineString(
                            [(values[0], values[1]), (values[2], values[3])]
                        )
                        if segment.length <= 0:
                            reason = "CONNECTION_SPATIAL_EXTENT_UNVERIFIED"
                        footprints.append(segment.buffer(barrel["Span"] / 2))
                    if not culverts.empty:
                        for _, group in culverts.groupby("GroupIndex"):
                            if len(group) != group.iloc[0]["NumBarrels"]:
                                reason = "CONNECTION_SPATIAL_EXTENT_UNVERIFIED"
                    support = unary_union(footprints)
            gates_verified = False
            if allow_extended_support and data["HasGate"] and support is not None:
                try:
                    gate_lines = GeomLateral.get_connection_gate_lines(
                        geom_file, data["Name"]
                    )
                    gates = data["Gates"]
                    widths = []
                    for gate in gates.to_dict("records"):
                        width, height = gate["Width"], gate["Height"]
                        stations = gate["OpeningStations"]
                        if (
                            width is None or height is None
                            or not math.isfinite(width) or not math.isfinite(height)
                            or width <= 0 or height <= 0
                            or gate["NumOpenings"] != len(stations)
                            or not stations
                            or any(not math.isfinite(s) for s in stations)
                        ):
                            raise ValueError("Incomplete gate opening dimensions")
                        widths.extend([width] * len(stations))
                    if not widths or len(widths) != len(gate_lines):
                        raise ValueError("Gate GIS inventory differs from opening count")
                    support = unary_union([
                        support,
                        *[line.buffer(width / 2) for line, width in zip(
                            gate_lines.geometry, widths, strict=True
                        )],
                    ])
                    gates_verified = True
                except (ValueError, OSError):
                    reason = "CONNECTION_SPATIAL_EXTENT_UNVERIFIED"
            # Culvert records are decoded above; bridge/gate/breach/unknown
            # extent cannot be inferred merely from the connection centerline.
            extended_empty = set()
            if allow_extended_support:
                block = data["RawBlock"].splitlines(keepends=True)
                extended_empty = {
                    block[i] for i in GeomLateral._empty_connection_record_indices(
                        block, allow_extended_support=True
                    )
                }
            unknown = [
                r
                for r in data["UnknownRecords"]
                if not r.startswith(
                    (
                        "Connection Culv=",
                        "Conn Culvert Barrel=",
                        "Conn Culv Bottom n=",
                        "Conn Culv HTab",
                    )
                )
                and not (
                    allow_extended_support and (
                        r.startswith(("Conn CellSize Min=", "Conn CellSize Max="))
                        or r in extended_empty
                    )
                )
                and not (
                    gates_verified and r.startswith((
                        "Conn Gate Opening=",
                        "Connection Gate User Curve Set=",
                        "Connection Gate User Curve Set Headwater=",
                        "Connection Gate User Curve Set Gate Opening=",
                    ))
                )
            ]
            if (
                (data["HasGate"] and not gates_verified)
                or data["Breach"]
                or data["Conn Routing Type"] != 1
                or unknown
                or data["ParseIssues"]
            ):
                reason = "CONNECTION_SPATIAL_EXTENT_UNVERIFIED"
            if (
                coefficient is None
                or not math.isfinite(coefficient)
                or coefficient <= 0
            ):
                reason = "CONNECTION_PHYSICAL_PARAMETERS_UNVERIFIED"
            action = "block"
            if reason is None:
                if data["From"] not in area_names or data["To"] not in area_names:
                    reason = "CONNECTION_ENDPOINT_UNVERIFIED"
                elif data["From"] not in retained or data["To"] not in retained:
                    reason = "CONNECTION_ENDPOINT_REMOVED"
                elif support.disjoint(child_boundary):
                    if support.disjoint(child_boundary.buffer(tolerance)):
                        action, reason = "drop", "CONNECTION_OUTSIDE_CHILD"
                    else:
                        reason = "CONNECTION_NEAR_CHILD_BOUNDARY"
                elif not child_boundary.covers(support):
                    reason = "CONNECTION_CROSSES_CHILD_BOUNDARY"
                else:
                    action, reason = "keep", "CONNECTION_FULLY_CONTAINED"
            rows.append(
                {
                    "Name": data["Name"],
                    "From": data["From"],
                    "To": data["To"],
                    "action": action,
                    "reason": reason,
                    "geometry": support,
                }
            )
            if allow_extended_support:
                rows[-1]["gate_group_count"] = len(data["Gates"]) if gates_verified else 0
        columns = ["Name", "From", "To", "action", "reason", "geometry"]
        if allow_extended_support:
            columns.insert(-1, "gate_group_count")
        return gpd.GeoDataFrame(
            rows,
            columns=columns,
            geometry="geometry",
        )

    @staticmethod
    @log_call
    def get_connection_gate_lines(
        geom_file: str | Path, connection_name: str,
    ) -> "GeoDataFrame":
        """Read complete explicit gate opening GIS polylines without mutation.

        Coordinates retain model horizontal units and have no inferred CRS.
        Returns opening_index (one-based), opening_name and geometry. Missing GIS lines
        return an empty frame; duplicate indexes, incomplete declared coordinate
        counts, nonfinite coordinates or zero-length lines raise ValueError.
        Stationing alone is never substituted for explicit gate GIS evidence.
        """
        import geopandas as gpd
        from shapely.geometry import LineString

        with Path(geom_file).open(encoding="utf-8", errors="surrogateescape") as stream:
            lines = stream.readlines()
        found = GeomLateral._find_connection_block(lines, connection_name)
        if found is None:
            raise ValueError(f"Connection not found: {connection_name}")
        block = found[2]
        records = []
        for i, line in enumerate(block):
            if not line.startswith("Conn Gate Opening="):
                continue
            fields = line.split("=", 1)[1].strip().split(",")
            if len(fields) != 3:
                raise ValueError("Invalid gate opening GIS header")
            index, count = int(fields[0]), int(fields[2])
            values = []
            for payload in block[i + 1:]:
                if "=" in payload or payload.startswith("Conn BR:"):
                    break
                if payload.strip():
                    values.extend(GeomParser.parse_fixed_width(
                        payload, GeomLateral.CONN_LINE_COLUMN
                    ))
            if (
                index <= 0 or count < 2 or len(values) != count * 2
                or any(not math.isfinite(v) for v in values)
            ):
                raise ValueError("Incomplete gate opening GIS coordinates")
            geometry = LineString(list(zip(values[::2], values[1::2], strict=True)))
            if not geometry.is_valid or geometry.length <= 0:
                raise ValueError("Invalid gate opening GIS line")
            records.append({"opening_index": index, "opening_name": fields[1], "geometry": geometry})
        indexes = [r["opening_index"] for r in records]
        if sorted(indexes) != list(range(1, len(records) + 1)):
            raise ValueError("Gate opening GIS indexes must be unique and consecutive")
        return gpd.GeoDataFrame(
            sorted(records, key=lambda r: r["opening_index"]),
            columns=["opening_index", "opening_name", "geometry"], geometry="geometry",
        )

    @staticmethod
    def _format_profile_values(
        values: List[float],
        column_width: int = 8,
        values_per_line: int = 10,
    ) -> List[str]:
        """Format profile values with adaptive precision to fit column width.

        Uses maximum decimal precision (up to 3) that fits each value within
        the column width while guaranteeing at least one leading space for
        whitespace-delimited parsing by HEC-RAS.
        """
        lines = []
        for i in range(0, len(values), values_per_line):
            row_values = values[i:i + values_per_line]
            parts = []
            for v in row_values:
                for prec in range(3, -1, -1):
                    formatted = f'{v:{column_width}.{prec}f}'
                    if len(formatted) <= column_width and formatted[0] == ' ':
                        parts.append(formatted)
                        break
                else:
                    parts.append(f'{int(round(v)):>{column_width}d}')
            lines.append(''.join(parts) + '\n')
        return lines

    @staticmethod
    def _is_connection_header(line: str) -> bool:
        """Return True when *line* starts a SA/2D connection block."""
        return line.startswith(GeomLateral.CONNECTION_HEADER_PREFIXES)

    @staticmethod
    def _connection_keyword(line: str) -> Optional[str]:
        """Return the connection header keyword used by *line*."""
        for keyword in GeomLateral.CONNECTION_HEADER_KEYWORDS:
            if line.startswith(f"{keyword}="):
                return keyword
        return None

    @staticmethod
    def _extract_connection_header(line: str) -> Dict[str, Any]:
        """Parse a connection header line into name and optional centroid fields."""
        keyword = GeomLateral._connection_keyword(line)
        if keyword is None:
            return {
                'Header': None,
                'Name': "",
                'RawName': "",
                'CenterX': None,
                'CenterY': None,
            }

        value_str = GeomParser.extract_keyword_value(line, keyword)
        parts = value_str.split(',')
        raw_name = parts[0] if parts else value_str

        data = {
            'Header': keyword,
            'Name': raw_name.strip(),
            'RawName': raw_name,
            'CenterX': None,
            'CenterY': None,
        }

        if len(parts) > 1 and parts[1].strip():
            try:
                data['CenterX'] = float(parts[1].strip())
            except ValueError:
                pass

        if len(parts) > 2 and parts[2].strip():
            try:
                data['CenterY'] = float(parts[2].strip())
            except ValueError:
                pass

        return data

    @staticmethod
    def _is_connection_block_terminator(line: str) -> bool:
        """Return True when *line* starts a new top-level geometry block."""
        return line.startswith(GeomLateral.CONNECTION_BLOCK_TERMINATORS)

    @staticmethod
    def _iter_connection_blocks(lines: List[str]):
        """Yield (start_idx, end_idx, block_lines, header_data) for connection blocks."""
        i = 0
        while i < len(lines):
            if GeomLateral._is_connection_header(lines[i]):
                start_idx = i
                header_data = GeomLateral._extract_connection_header(lines[i])
                end_idx = i + 1

                while end_idx < len(lines):
                    if GeomLateral._is_connection_block_terminator(lines[end_idx]):
                        break
                    end_idx += 1

                yield start_idx, end_idx, lines[start_idx:end_idx], header_data
                i = end_idx
                continue

            i += 1

    @staticmethod
    def _find_connection_block(lines: List[str], connection_name: str):
        """Return the connection block matching a stripped or raw connection name."""
        for start_idx, end_idx, block_lines, header_data in GeomLateral._iter_connection_blocks(lines):
            if GeomLateral._connection_name_matches(header_data, connection_name):
                return start_idx, end_idx, block_lines, header_data
        return None

    @staticmethod
    def _connection_name_matches(header_data: Dict[str, Any], connection_name: str) -> bool:
        """True when a parsed connection header carries ``connection_name``."""
        return (
            header_data['Name'] == connection_name
            or header_data['RawName'] == connection_name
            or header_data['RawName'].strip() == connection_name.strip()
        )

    @staticmethod
    def _stamp_connection(lines: List[str], start: int) -> None:
        """Update the connection stamp before committing an edit."""
        end = next(
            (i for i in range(start + 1, len(lines))
             if GeomLateral._is_connection_block_terminator(lines[i])),
            len(lines),
        )
        key = "Connection Last Edited Time"
        if not any(line.startswith(f"{key}=") for line in lines[start + 1:end]):
            end = next(
                (i for i in range(start + 1, end)
                 if lines[i].startswith(("Connection Up SA=", "From Storage Area=", "From 2D Area="))),
                end,
            )
        GeomParser._stamp_structure_edit_time(lines, start + 1, end, key)

    @staticmethod
    def _find_connection_profile_marker(block_lines: List[str]) -> Optional[Tuple[int, str, int]]:
        """Return (local index, keyword, point count) for a connection crest profile."""
        for idx, line in enumerate(block_lines):
            for keyword in GeomLateral.CONNECTION_PROFILE_KEYWORDS:
                if line.startswith(f"{keyword}="):
                    count_str = GeomParser.extract_keyword_value(line, keyword)
                    try:
                        return idx, keyword, int(count_str.strip())
                    except ValueError:
                        return idx, keyword, 0
        return None

    @staticmethod
    def _parse_paired_data(lines: List[str], start_idx: int, count: int) -> pd.DataFrame:
        """Parse station/elevation fixed-width pairs from *lines*."""
        total_values = count * 2
        values = []
        i = start_idx

        while len(values) < total_values and i < len(lines):
            if '=' in lines[i]:
                break
            parsed = GeomParser.parse_fixed_width(lines[i], GeomLateral.FIXED_WIDTH_COLUMN)
            values.extend(parsed)
            i += 1

        stations = values[0::2]
        elevations = values[1::2]

        return pd.DataFrame({
            'Station': stations[:count],
            'Elevation': elevations[:count],
        })

    @staticmethod
    def _storage_area_type_map(lines: List[str]) -> Dict[str, bool]:
        """Map storage-area names to True when the area is a 2D flow area."""
        area_types = {}
        i = 0

        while i < len(lines):
            line = lines[i]
            if not line.startswith("Storage Area="):
                i += 1
                continue

            value_str = GeomParser.extract_keyword_value(line, "Storage Area")
            parts = [p.strip() for p in value_str.split(',')]
            area_name = parts[0] if parts else value_str.strip()
            is_2d = False

            j = i + 1
            while j < len(lines):
                if lines[j].startswith(("Storage Area=", "Connection=", "SA/2D Area Conn=", "River Reach=")):
                    break
                if lines[j].startswith("Storage Area Is2D="):
                    is2d_str = GeomParser.extract_keyword_value(lines[j], "Storage Area Is2D")
                    try:
                        is_2d = int(is2d_str.strip()) == -1
                    except ValueError:
                        is_2d = False
                j += 1

            area_types[area_name] = is_2d
            i = j

        return area_types

    @staticmethod
    def _classify_connection(
        from_area: Optional[str],
        to_area: Optional[str],
        area_types: Dict[str, bool],
        fallback: str = "Unknown",
    ) -> str:
        """Classify a connection as SA/2D when storage-area metadata is available."""
        if not from_area or not to_area:
            return fallback

        def label(area_name: str) -> Optional[str]:
            key = area_name.strip()
            if key in area_types:
                return "2D" if area_types[key] else "SA"
            return None

        from_label = label(from_area)
        to_label = label(to_area)
        if from_label and to_label:
            return f"{from_label} to {to_label}"

        return fallback

    @staticmethod
    def _parse_optional_int(value: str) -> Optional[int]:
        try:
            return int(value.strip())
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _parse_optional_float(value: str) -> Optional[float]:
        try:
            return float(value.strip())
        except (TypeError, ValueError):
            return None

    CONN_LINE_COLUMN = 16
    CONN_LINE_VALUES_PER_LINE = 4

    @staticmethod
    def _polyline_centroid(coords: List[Tuple[float, float]]) -> Tuple[float, float]:
        """Return the average XY of a polyline for the connection header."""
        xs = [c[0] for c in coords]
        ys = [c[1] for c in coords]
        return sum(xs) / len(xs), sum(ys) / len(ys)

    @staticmethod
    def _pad_name(name: str, width: int = 16) -> str:
        """Pad a native name without silently truncating its identifier."""
        if not isinstance(name, str) or not name.strip() or len(name) > width:
            raise ValueError(f"Name must contain 1 to {width} characters: {name!r}")
        if any(c in name for c in ",\r\n="):
            raise ValueError(f"Invalid native name: {name!r}")
        return name.ljust(width)

    @staticmethod
    def _connection_insert_index(lines: List[str]) -> int:
        """Return the line index where a new connection block should be inserted.

        Inserts after the last existing connection block, or before the first
        ``BC Line Name=`` block.  Falls back to end-of-file.
        """
        last_conn_end = None
        for start_idx, end_idx, _, _ in GeomLateral._iter_connection_blocks(lines):
            last_conn_end = end_idx

        if last_conn_end is not None:
            return last_conn_end

        for i, line in enumerate(lines):
            if line.startswith("BC Line Name="):
                return i

        return len(lines)

    @staticmethod
    def _build_connection_block(
        name: str,
        coords: List[Tuple[float, float]],
        upstream: str,
        downstream: str,
        *,
        routing_type: int = 1,
        weir_width: float = 100.0,
        weir_coef: float = 3.0,
        overflow_method_2d: bool = True,
    ) -> List[str]:
        """Assemble a complete modern ``Connection=`` block as a list of lines."""
        cx, cy = GeomLateral._polyline_centroid(coords)
        up_padded = GeomLateral._pad_name(upstream)
        dn_padded = GeomLateral._pad_name(downstream)

        lines: List[str] = []
        lines.append(f"Connection={GeomLateral._pad_name(name)},{cx},{cy}\n")
        lines.append("Connection Desc=\n")
        lines.append(f"Connection Line={len(coords)}\n")
        lines.extend(GeomStorage._format_breakline_coord_lines(coords))
        lines.append(f"Connection Up SA={up_padded}\n")
        lines.append(f"Connection Dn SA={dn_padded}\n")
        lines.append(f"Conn Routing Type= {routing_type} \n")
        lines.append("Conn Use RC Family=False\n")
        lines.append(f"Conn OverFlow Method 2D={'True' if overflow_method_2d else 'False'}\n")
        lines.append(f"Conn Weir WD={weir_width}\n")
        lines.append(f"Conn Weir Coef={weir_coef}\n")
        # Default 2-point flat weir profile at elevation 0
        lines.append("Conn Weir SE= 2 \n")
        lines.append(
            GeomParser.format_fixed_width(
                [0.0, 0.0, 1.0, 0.0],
                column_width=GeomLateral.FIXED_WIDTH_COLUMN,
                values_per_line=GeomLateral.VALUES_PER_LINE,
                precision=3,
            )[0]
        )
        lines.append("Conn Outlet Rating Curve= 0 ,False,,\n")
        return lines

    @staticmethod
    def _format_gate_block(gates) -> List[str]:
        """Format gate definitions as HEC-RAS connection gate lines.

        *gates* may be a DataFrame or list of dicts with keys:
        GateName, Width, Height, InvertElevation, GateCoefficient, NumOpenings,
        OpeningStations.
        """
        if isinstance(gates, pd.DataFrame):
            gate_rows = gates.to_dict('records')
        else:
            gate_rows = list(gates)

        lines: List[str] = []
        for g in gate_rows:
            name = g.get('GateName', 'Gate')
            width = g.get('Width', 1.0)
            height = g.get('Height', 1.0)
            invert = g.get('InvertElevation', 0.0)
            coef = g.get('GateCoefficient', 0.65)
            num_openings = int(g.get('NumOpenings', 1))
            stations = g.get('OpeningStations', [])

            def _fmt_num(v):
                """Format number: integer if whole, else float."""
                return str(int(v)) if float(v) == int(float(v)) else str(v)

            lines.append(
                "Conn Gate Name Wd,H,Inv,GCoef,Exp_T,Exp_O,Exp_H,Type,WCoef,Is_Ogee,SpillHt,DesHd,#Openings\n"
            )
            lines.append(
                f"{name},{_fmt_num(width)},{_fmt_num(height)},{_fmt_num(invert)},{coef},0,1,0.5, 0 ,3, 0 ,,, {num_openings} ,0,0.8, 0 ,{coef},,0,0,0, 0 \n"
            )
            if stations:
                station_lines = GeomParser.format_fixed_width(
                    [float(s) for s in stations],
                    column_width=GeomLateral.FIXED_WIDTH_COLUMN,
                    values_per_line=GeomLateral.VALUES_PER_LINE,
                    precision=0,
                )
                lines.extend(station_lines)
            for idx in range(num_openings):
                lines.append(f"Conn Gate Opening={idx + 1},Opening #{idx + 1},0\n")
            lines.append("\n")

        return lines

    @staticmethod
    @log_call
    def get_lateral_structures(geom_file: Union[str, Path],
                               river: Optional[str] = None) -> pd.DataFrame:
        """
        Extract lateral weir structure metadata from geometry file.

        Parameters:
            geom_file (Union[str, Path]): Path to geometry file
            river (Optional[str]): Filter by specific river name

        Returns:
            pd.DataFrame: DataFrame with columns:
                - River (str): River name
                - Reach (str): Reach name
                - Name (str): Lateral weir name
                - StartRS (str): Starting river station
                - EndRS (str): Ending river station
                - NumPoints (int): Number of station/elevation points

        Raises:
            FileNotFoundError: If geometry file doesn't exist

        Example:
            >>> laterals = GeomLateral.get_lateral_structures("model.g01")
            >>> for _, row in laterals.iterrows():
            ...     print(f"Lateral: {row['Name']} from RS {row['StartRS']} to {row['EndRS']}")
        """
        geom_file = Path(geom_file)

        if not geom_file.exists():
            raise FileNotFoundError(f"Geometry file not found: {geom_file}")

        try:
            with open(geom_file, 'r', encoding='utf-8', errors='replace') as f:
                lines = f.readlines()

            laterals = []
            current_river = None
            current_reach = None
            i = 0

            while i < len(lines):
                line = lines[i]

                # Track current river/reach
                if line.startswith("River Reach="):
                    values = GeomParser.extract_comma_list(line, "River Reach")
                    if len(values) >= 2:
                        current_river = values[0]
                        current_reach = values[1]

                # Find lateral weir definition
                elif line.startswith("Lat Struct="):
                    if river is not None and current_river != river:
                        i += 1
                        continue

                    lat_values = GeomParser.extract_comma_list(line, "Lat Struct")
                    lat_name = lat_values[0] if lat_values else ""

                    # Look for additional data
                    start_rs = None
                    end_rs = None
                    num_points = 0

                    for j in range(i+1, min(i+30, len(lines))):
                        if lines[j].startswith("Lat Struct RS="):
                            rs_values = GeomParser.extract_comma_list(lines[j], "Lat Struct RS")
                            if len(rs_values) >= 2:
                                start_rs = rs_values[0]
                                end_rs = rs_values[1]

                        elif lines[j].startswith("#Lat Struct Sta/Elev="):
                            count_str = GeomParser.extract_keyword_value(lines[j], "#Lat Struct Sta/Elev")
                            try:
                                num_points = int(count_str.strip())
                            except ValueError:
                                pass
                            break

                        # Stop at next structure
                        if lines[j].startswith("Lat Struct=") or lines[j].startswith("River Reach="):
                            break

                    laterals.append({
                        'River': current_river,
                        'Reach': current_reach,
                        'Name': lat_name,
                        'StartRS': start_rs,
                        'EndRS': end_rs,
                        'NumPoints': num_points
                    })

                i += 1

            df = pd.DataFrame(laterals)
            logger.debug(f"Found {len(df)} lateral structures in {geom_file.name}")
            return df

        except FileNotFoundError:
            raise
        except Exception as e:
            logger.error(f"Error reading lateral structures: {str(e)}")
            raise IOError(f"Failed to read lateral structures: {str(e)}")

    # Records that end a lateral structure node block. The last node of the
    # last reach can be followed directly by end-of-file geometry settings.
    LATERAL_BLOCK_TERMINATORS = (
        *CONNECTION_BLOCK_TERMINATORS,
        "Reach=",
        "BreakLine Name=",
        "Stream Node=",
        "Use User Specified Reach Order=",
        "User Specified Reach Order=",
        "GIS Ratio Cuts To Invert=",
        "GIS Limit At Bridges=",
        "Composite Channel Slope=",
    )
    # Keyed records that belong to a Type 6 lateral structure node.
    LATERAL_RECORD_PREFIXES = ("Node ", "Lateral Weir ", "LW ")

    @staticmethod
    def _validate_lateral_block(block: List[str], station: str) -> None:
        """Raise unless every line after a Type 6 header is lateral-structure grammar.

        The block extent comes from a terminator list. This check proves the
        extent: an unrecognized record means the list missed a top-level record,
        so nothing is deleted.
        """
        in_description = False
        in_gate_table = False
        for line in block:
            text = line.rstrip("\r\n")
            if in_description:
                in_description = not text.startswith("END DESCRIPTION")
                continue
            if text.startswith("BEGIN DESCRIPTION"):
                in_description = True
                continue
            if not text.strip() or text[:1] in " -.0123456789":
                continue  # blank separator or fixed-width data row
            if text.startswith("LW Gate Name"):
                in_gate_table = True
                continue
            if text.startswith(GeomLateral.LATERAL_RECORD_PREFIXES):
                in_gate_table = False
                continue
            if in_gate_table and "," in text and "=" not in text:
                continue  # gate definition row under its LW Gate Name header
            raise ValueError(
                f"Lateral station {station} is followed by unrecognized record "
                f"{text[:60]!r}; refusing to infer the block extent"
            )
        if in_description:
            raise ValueError(f"Lateral station {station} has an unterminated description")

    @staticmethod
    def _read_model_lines(path: Path) -> Tuple[List[bytes], List[str]]:
        """Return exact byte lines and their record text for a plan or flow file.

        Text is lossless except that description lines are blank, so free text
        is never read as a record. Both lists share line indices.
        """
        from ._node_delete import visible_model_texts

        raw_lines = path.read_bytes().splitlines(keepends=True)
        texts = [
            line.decode("utf-8", errors="surrogateescape").rstrip("\r\n")
            for line in raw_lines
        ]
        return raw_lines, visible_model_texts(texts, path)

    @staticmethod
    def _plans_for_geometry(geom_file: Path) -> List[Tuple[Path, Optional[Path]]]:
        """Return ``(plan_file, unsteady_file)`` for sibling plans bound to a geometry."""
        extension = geom_file.suffix[1:].lower()
        plans = []
        for plan_path in sorted(geom_file.parent.glob(f"{geom_file.stem}.[pP][0-9][0-9]")):
            if not plan_path.is_file():
                continue
            geom_ref = flow_ref = None
            for text in GeomLateral._read_model_lines(plan_path)[1]:
                key, separator, value = text.partition("=")
                if not separator:
                    continue
                if key == "Geom File":
                    geom_ref = value.strip().lower()
                elif key == "Flow File":
                    flow_ref = value.strip()
            if geom_ref != extension:
                continue
            unsteady = None
            if flow_ref and flow_ref[:1].lower() == "u":
                unsteady = geom_file.parent / f"{geom_file.stem}.{flow_ref}"
            plans.append((plan_path, unsteady))
        return plans

    @staticmethod
    @log_call
    def delete_lateral_structures(
        geom_file: Union[str, Path],
        river: str,
        reach: str,
        stations: Sequence[str],
    ) -> Path:
        """Remove Type 6 lateral weir blocks from one river reach.

        Every line between a removed node header and the next node, reach, or
        top-level geometry record must be a lateral-structure record. Otherwise
        the method raises without writing.

        The method reads the plan files beside the geometry that share its
        project name and use this geometry. It refuses the deletion when an
        unsteady flow file referenced by one of those plans has a boundary
        condition at a removed lateral. Remove that boundary first. After the
        geometry write succeeds and is rechecked, the method removes plan
        breach blocks at the removed stations. Plan bytes outside those blocks
        are preserved, and each edited plan receives a unique ``.bak`` backup.

        ``BEGIN DESCRIPTION`` ... ``END DESCRIPTION`` text is never read as
        records; an unterminated description raises before writing. The
        geometry is rewritten with CRLF line endings, so an LF or mixed-ending
        file comes back as CRLF; every other line keeps its text. The written
        file must equal the expected lines exactly, or the original is
        restored and ``IOError`` is raised.

        Reinitialize any loaded project to refresh its geometry metadata, and
        preprocess the geometry again before computing.

        Args:
            geom_file: Plain-text geometry file to update in place.
            river: Exact river name.
            reach: Exact reach name.
            stations: Unique river station identifiers as strings.

        Returns:
            Path to the backup of the geometry before this edit.

        Raises:
            ValueError: A station is missing, ambiguous, lacks a lateral weir
                block, contains an unrecognized record, or is referenced by an
                unsteady flow boundary condition, or a description is
                unterminated.
            IOError: The written geometry differs from the expected lines (the
                original is restored).
        """
        if isinstance(stations, str) or not stations or any(
            not isinstance(station, str) or not station.strip() for station in stations
        ):
            raise ValueError("Supply nonempty lateral station identifiers as a sequence of strings")
        requested = set(stations)
        if len(requested) != len(stations):
            raise ValueError("Supply unique lateral station identifiers")

        path = Path(geom_file)
        with path.open(encoding="utf-8", errors="surrogateescape") as stream:
            lines = stream.readlines()
        from ._node_delete import visible_records, write_geometry_exactly

        # Description text is never read as records (it is blanked, indices kept).
        visible = visible_records(lines, path)
        found = GeomLateral._find_lateral_blocks(visible, river, reach, requested)
        if missing := requested.difference(found):
            raise ValueError(f"Lateral station(s) absent in {river}/{reach}: {sorted(missing)}")

        # Collect every external reference before writing anything.
        plans = GeomLateral._plans_for_geometry(path)
        boundaries = []
        for unsteady in sorted({u for _, u in plans if u is not None and u.is_file()}):
            for number, text in enumerate(GeomLateral._read_model_lines(unsteady)[1], 1):
                if not text.startswith("Boundary Location="):
                    continue
                parts = [part.strip() for part in text.split("=", 1)[1].split(",")]
                if parts[:2] == [river, reach] and requested.intersection(parts[2:4]):
                    boundaries.append(f"{unsteady.name} line {number}")
        if boundaries:
            raise ValueError(
                f"Unsteady boundary conditions reference lateral station(s) {sorted(requested)} "
                f"in {river}/{reach}: {'; '.join(boundaries)}. Remove them before deleting "
                "the lateral structures."
            )
        from ..RasBreach import RasBreach

        plan_edits = []
        for plan_path, _ in plans:
            raw_lines, texts = GeomLateral._read_model_lines(plan_path)
            spans = [
                (block.start_index, block.end_index)
                for block in RasBreach._parse_breach_blocks(texts)
                if (block.location.river, block.location.reach) == (river, reach)
                and block.location.station in requested
            ]
            if spans:
                for start, end in sorted(spans, reverse=True):
                    del raw_lines[start:end]
                plan_edits.append((plan_path, b"".join(raw_lines), len(spans)))

        for start, end in sorted(found.values(), reverse=True):
            del lines[start:end]
        backup = write_geometry_exactly(path, lines)

        with path.open(encoding="utf-8", errors="surrogateescape") as stream:
            written_lines = visible_records(stream.readlines(), path)
        remaining = GeomLateral._find_lateral_blocks(written_lines, river, reach, requested)
        if remaining:
            GeomParser.rollback_geometry(path, backup)
            raise IOError(f"Geometry write did not remove lateral station(s) {sorted(remaining)}")

        written = []
        try:
            for plan_path, data, count in plan_edits:
                plan_backup = GeomParser.create_backup(plan_path)
                _replace_ras_bytes(plan_path, data)
                written.append((plan_path, plan_backup))
                logger.info(
                    "Removed %d breach block(s) from %s (backup %s)",
                    count, plan_path.name, plan_backup.name,
                )
        except Exception:
            for plan_path, plan_backup in written:
                _replace_ras_bytes(plan_path, plan_backup.read_bytes())
            GeomParser.rollback_geometry(path, backup)
            raise
        return backup

    @staticmethod
    def _find_lateral_blocks(
        lines: List[str], river: str, reach: str, requested: set
    ) -> Dict[str, Tuple[int, int]]:
        """Locate validated Type 6 blocks for the requested stations in one reach."""
        station_key = "Type RM Length L Ch R"
        station_prefix = f"{station_key} ="
        reach_terminators = GeomLateral.LATERAL_BLOCK_TERMINATORS
        block_terminators = (*reach_terminators, "Reach XS=", station_prefix)
        found = {}
        within_reach = False
        for index, line in enumerate(lines):
            location = GeomParser.extract_river_reach(line)
            if location is not None:
                within_reach = location == (river, reach)
            elif line.startswith(reach_terminators):
                within_reach = False
            elif within_reach and line.startswith(station_prefix):
                fields = GeomParser.extract_comma_list(line, station_key)
                if len(fields) < 2 or fields[1] not in requested:
                    continue
                station = fields[1]
                if fields[0] != "6" or station in found:
                    raise ValueError(f"Expected one Type 6 lateral at station {station}")
                end = next(
                    (i for i in range(index + 1, len(lines)) if lines[i].startswith(block_terminators)),
                    len(lines),
                )
                if not any(record.startswith("Lateral Weir ") for record in lines[index + 1:end]):
                    raise ValueError(f"Missing lateral weir records at station {station}")
                GeomLateral._validate_lateral_block(lines[index + 1:end], station)
                found[station] = index, end
        return found

    @staticmethod
    @log_call
    def get_weir_profile(geom_file: Union[str, Path],
                        lateral_name: str) -> pd.DataFrame:
        """
        Extract station/elevation profile for a lateral weir.

        Parameters:
            geom_file (Union[str, Path]): Path to geometry file
            lateral_name (str): Lateral weir name

        Returns:
            pd.DataFrame: DataFrame with columns:
                - Station (float): Station along weir
                - Elevation (float): Weir crest elevation

        Raises:
            FileNotFoundError: If geometry file doesn't exist
            ValueError: If lateral weir not found

        Example:
            >>> profile = GeomLateral.get_weir_profile("model.g01", "Spillway")
            >>> print(f"Weir profile has {len(profile)} points")
            >>> print(f"Crest elevation range: {profile['Elevation'].min():.1f} to {profile['Elevation'].max():.1f}")
        """
        geom_file = Path(geom_file)

        if not geom_file.exists():
            raise FileNotFoundError(f"Geometry file not found: {geom_file}")

        try:
            with open(geom_file, 'r', encoding='utf-8', errors='replace') as f:
                lines = f.readlines()

            # Find the lateral weir
            lat_idx = None
            for i, line in enumerate(lines):
                if line.startswith("Lat Struct="):
                    lat_values = GeomParser.extract_comma_list(line, "Lat Struct")
                    if lat_values and lat_values[0] == lateral_name:
                        lat_idx = i
                        break

            if lat_idx is None:
                raise ValueError(f"Lateral weir not found: {lateral_name}")

            # Find station/elevation data
            for j in range(lat_idx+1, min(lat_idx+GeomLateral.DEFAULT_SEARCH_RANGE, len(lines))):
                if lines[j].startswith("#Lat Struct Sta/Elev="):
                    count_str = GeomParser.extract_keyword_value(lines[j], "#Lat Struct Sta/Elev")
                    count = int(count_str.strip())

                    # Parse paired data
                    total_values = count * 2
                    values = []
                    k = j + 1
                    while len(values) < total_values and k < len(lines):
                        if '=' in lines[k]:
                            break
                        parsed = GeomParser.parse_fixed_width(lines[k], GeomLateral.FIXED_WIDTH_COLUMN)
                        values.extend(parsed)
                        k += 1

                    # Split into stations and elevations
                    stations = values[0::2]
                    elevations = values[1::2]

                    df = pd.DataFrame({
                        'Station': stations[:count],
                        'Elevation': elevations[:count]
                    })

                    logger.debug(f"Extracted {len(df)} profile points for lateral {lateral_name}")
                    return df

                # Stop at next structure
                if lines[j].startswith("Lat Struct="):
                    break

            raise ValueError(f"Station/elevation data not found for lateral {lateral_name}")

        except FileNotFoundError:
            raise
        except ValueError:
            raise
        except Exception as e:
            logger.error(f"Error reading lateral weir profile: {str(e)}")
            raise IOError(f"Failed to read lateral weir profile: {str(e)}")

    @staticmethod
    @log_call
    def get_connections(geom_file: Union[str, Path]) -> pd.DataFrame:
        """
        Extract SA/2D area connection metadata from geometry file.

        Connections include storage area to storage area connections, storage area
        to 2D flow area connections, and 2D to 2D flow area connections.

        Parameters:
            geom_file (Union[str, Path]): Path to geometry file

        Returns:
            pd.DataFrame: DataFrame with columns:
                - Name (str): Connection name
                - Type (str): Connection type (SA to SA, SA to 2D, etc.)
                - From (str): Upstream area name
                - To (str): Downstream area name
                - NumPoints (int): Number of station/elevation points in weir profile
                - Conn Routing Type (int): Routing method from the geometry file.
                  1 = standard connection (weir/weir-with-gates).
                  32 = bridge connection with full hydraulic sub-records
                  (deck, bridge opening cross-sections, piers, approach
                  cross-sections, and hydraulic coefficients in ``Conn BR:``
                  blocks).
                - HasGate (bool): Whether the connection has gate definitions
                - HasCulvert (bool): Whether the connection has culvert definitions

        Raises:
            FileNotFoundError: If geometry file doesn't exist

        Example:
            >>> connections = GeomLateral.get_connections("model.g01")
            >>> bridges = connections[connections["Conn Routing Type"] == 32]
            >>> print(f"Found {len(bridges)} bridge connections")
        """
        geom_file = Path(geom_file)

        if not geom_file.exists():
            raise FileNotFoundError(f"Geometry file not found: {geom_file}")

        try:
            with open(geom_file, 'r', encoding='utf-8', errors='replace') as f:
                lines = f.readlines()

            connections = []
            area_types = GeomLateral._storage_area_type_map(lines)

            for start_idx, end_idx, block_lines, header_data in GeomLateral._iter_connection_blocks(lines):
                from_area = None
                to_area = None
                conn_type = "Unknown"
                routing_type = None
                line_points = None
                has_gate = False
                has_culvert = False

                for block_line in block_lines[1:]:
                    if block_line.startswith("From Storage Area="):
                        from_area = GeomParser.extract_keyword_value(block_line, "From Storage Area").strip()
                    elif block_line.startswith("To Storage Area="):
                        to_area = GeomParser.extract_keyword_value(block_line, "To Storage Area").strip()
                    elif block_line.startswith("From 2D Area="):
                        from_area = GeomParser.extract_keyword_value(block_line, "From 2D Area").strip()
                        conn_type = "2D to SA" if to_area else "2D to 2D"
                    elif block_line.startswith("To 2D Area="):
                        to_area = GeomParser.extract_keyword_value(block_line, "To 2D Area").strip()
                        if from_area:
                            conn_type = "SA to 2D"
                    elif block_line.startswith("Connection Up SA="):
                        from_area = GeomParser.extract_keyword_value(block_line, "Connection Up SA").strip()
                    elif block_line.startswith("Connection Dn SA="):
                        to_area = GeomParser.extract_keyword_value(block_line, "Connection Dn SA").strip()
                    elif block_line.startswith("Conn Routing Type="):
                        routing_type = GeomLateral._parse_optional_int(
                            GeomParser.extract_keyword_value(block_line, "Conn Routing Type")
                        )
                    elif block_line.startswith("Connection Line="):
                        line_points = GeomLateral._parse_optional_int(
                            GeomParser.extract_keyword_value(block_line, "Connection Line")
                        )
                    elif block_line.startswith("Conn Gate Name"):
                        has_gate = True
                    elif block_line.startswith(("Connection Culv=", "Conn Culv")):
                        has_culvert = True

                marker = GeomLateral._find_connection_profile_marker(block_lines)
                num_points = marker[2] if marker else 0

                if from_area and to_area:
                    conn_type = GeomLateral._classify_connection(
                        from_area,
                        to_area,
                        area_types,
                        fallback="SA/2D Connection" if header_data['Header'] == "Connection" else conn_type,
                    )
                    if conn_type == "Unknown":
                        conn_type = "SA to SA"

                connections.append({
                    'Name': header_data['Name'],
                    'Type': conn_type,
                    'From': from_area,
                    'To': to_area,
                    'NumPoints': num_points,
                    'Header': header_data['Header'],
                    'RawName': header_data['RawName'],
                    'CenterX': header_data['CenterX'],
                    'CenterY': header_data['CenterY'],
                    'LinePoints': line_points,
                    'Conn Routing Type': routing_type,
                    'HasGate': has_gate,
                    'HasCulvert': has_culvert,
                    'StartLine': start_idx + 1,
                    'EndLine': end_idx,
                })

            df = pd.DataFrame(connections)
            logger.debug(f"Found {len(df)} SA/2D connections in {geom_file.name}")
            return df

        except FileNotFoundError:
            raise
        except Exception as e:
            logger.error(f"Error reading connections: {str(e)}")
            raise IOError(f"Failed to read connections: {str(e)}")

    @staticmethod
    @log_call
    def get_connection_line_coords(
        geom_file: Union[str, Path],
        connection_name: str,
    ) -> pd.DataFrame:
        """
        Extract the polyline XY coordinates of a SA/2D connection line.

        Parameters:
            geom_file: Path to geometry file
            connection_name: Connection name

        Returns:
            pd.DataFrame: DataFrame with columns X, Y

        Raises:
            FileNotFoundError: If geometry file doesn't exist
            ValueError: If connection not found or has no line coordinates
        """
        geom_file = Path(geom_file)

        if not geom_file.exists():
            raise FileNotFoundError(f"Geometry file not found: {geom_file}")

        try:
            with open(geom_file, 'r', encoding='utf-8', errors='replace') as f:
                lines = f.readlines()

            block = GeomLateral._find_connection_block(lines, connection_name)
            if block is None:
                raise ValueError(f"Connection not found: {connection_name}")

            start_idx, end_idx, block_lines, _ = block

            line_idx = None
            num_points = 0
            for bi, bline in enumerate(block_lines):
                if bline.startswith("Connection Line="):
                    num_points = GeomLateral._parse_optional_int(
                        GeomParser.extract_keyword_value(bline, "Connection Line")
                    ) or 0
                    line_idx = bi
                    break

            if line_idx is None or num_points == 0:
                raise ValueError(f"No connection line data for {connection_name}")

            total_values = num_points * 2
            values_fw: List[float] = []
            values_ws: List[float] = []
            data_start = line_idx + 1

            i = data_start
            while len(values_fw) < total_values and i < len(block_lines):
                if '=' in block_lines[i]:
                    break
                raw = block_lines[i].rstrip('\n')
                for j in range(0, len(raw), GeomLateral.CONN_LINE_COLUMN):
                    chunk = raw[j:j + GeomLateral.CONN_LINE_COLUMN].strip()
                    if chunk:
                        try:
                            values_fw.append(float(chunk))
                        except ValueError:
                            pass
                parts = raw.split()
                for p in parts:
                    try:
                        values_ws.append(float(p))
                    except ValueError:
                        pass
                i += 1

            values = values_fw if len(values_fw) >= len(values_ws) else values_ws

            xs = values[0::2]
            ys = values[1::2]

            return pd.DataFrame({'X': xs[:num_points], 'Y': ys[:num_points]})

        except FileNotFoundError:
            raise
        except ValueError:
            raise
        except Exception as e:
            logger.error(f"Error reading connection line coords: {str(e)}")
            raise IOError(f"Failed to read connection line coords: {str(e)}")

    # ------------------------------------------------------------------
    # SA/2D connection culverts (Connection Culv=)
    # ------------------------------------------------------------------
    # Field order of a ``Connection Culv=`` record (mirrors the GUI):
    #   Shape, Rise, Span, Length, ManningsN, EntranceLoss, ExitLoss, Chart,
    #   Scale, UpstreamInvert, DownstreamInvert, NumBarrels, Name, <flag>, <blank>
    # A circular record holds the diameter, then a blank; a semi-circle holds its
    # rise. See GeomCulvert._dimensions_from_record.
    # Followed by a fixed-width station line (one US/DS pair per barrel), then one
    # ``Conn Culvert Barrel=<id>,<name>,2`` + a fixed-width ``US_x US_y DS_x DS_y``
    # coordinate line per barrel, then ``Conn Culv Bottom n=`` and HTab lines.
    # Verified against production LA LWI 2D models (HEC-RAS 6.31-6.41).
    CONN_CULV_SHAPE_NAMES = {
        1: "Circular", 2: "Box", 3: "Pipe Arch", 4: "Ellipse", 5: "Arch",
        6: "Semi-Circle", 7: "Low Profile Arch", 8: "High Profile Arch", 9: "Con Span",
    }

    @staticmethod
    def _parse_fw_floats(raw: str, col_width: int = 16,
                         expected_count: Optional[int] = None) -> List[float]:
        """Parse a coordinate/station line that may be fixed-width packed
        (no delimiter between abutting values) or whitespace separated.

        When ``expected_count`` is given, prefer whichever interpretation yields
        exactly that many values. A whitespace token wider than ``col_width``
        means the line is NOT fixed-width packed, so the whitespace split wins.
        """
        s = raw.rstrip("\n")
        fw: List[float] = []
        for j in range(0, len(s), col_width):
            chunk = s[j:j + col_width].strip()
            if chunk:
                try:
                    fw.append(float(chunk))
                except ValueError:
                    pass
        ws: List[float] = []
        for p in s.split():
            try:
                ws.append(float(p))
            except ValueError:
                pass
        if expected_count is not None:
            if len(fw) == expected_count:
                return fw
            if len(ws) == expected_count:
                return ws
        # a real token wider than the field => not packed fixed-width
        if ws and any(len(p) > col_width for p in s.split()):
            return ws
        return fw if len(fw) > len(ws) else ws

    @staticmethod
    @log_call
    def get_connection_culverts(geom_file: Union[str, Path],
                                connection_name: str) -> pd.DataFrame:
        """
        Read the culvert(s) on a SA/2D connection, one row per barrel.

        A 2D connection culvert stores explicit per-barrel GIS endpoint
        coordinates (unlike a 1D inline culvert, whose barrel line is derived).

        Returns:
            pd.DataFrame with columns: CulvertName, GroupIndex, Shape, ShapeName,
            Span, Rise, Length, ManningsN, EntranceLoss, ExitLoss, Chart, Scale,
            UpstreamInvert, DownstreamInvert, NumBarrels, BottomN, BarrelIndex,
            BarrelName, us_station, ds_station, us_x, us_y, ds_x, ds_y.
            Empty DataFrame if the connection has no culverts.
        """
        geom_file = Path(geom_file)
        if not geom_file.exists():
            raise FileNotFoundError(f"Geometry file not found: {geom_file}")
        with open(geom_file, "r", encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
        block = GeomLateral._find_connection_block(lines, connection_name)
        if block is None:
            raise ValueError(f"Connection not found: {connection_name}")
        _, _, block_lines, _ = block

        rows: List[Dict[str, Any]] = []
        group = 0
        i = 0
        n = len(block_lines)
        while i < n:
            line = block_lines[i]
            if not line.startswith("Connection Culv="):
                i += 1
                continue
            parts = line.split("=", 1)[1].split(",")
            def fnum(idx, default=float("nan")):
                try:
                    return float(parts[idx].strip())
                except (IndexError, ValueError):
                    return default
            shape = int(fnum(0)) if fnum(0) == fnum(0) else None
            span, rise = GeomCulvert._dimensions_from_record(shape, fnum(1), fnum(2))
            length = fnum(3)
            mann, ke, kex = fnum(4), fnum(5), fnum(6)
            chart, scale = int(fnum(7, 0)), int(fnum(8, 0))
            us_inv, ds_inv = fnum(9), fnum(10)
            nbar = int(fnum(11, 1))
            name = parts[12].strip() if len(parts) > 12 else ""

            # station line(s): one US/DS pair per barrel, 8-char fixed width.
            # >5 barrels wrap onto multiple lines (10 values/line), so accumulate
            # across lines until 2*NumBarrels values are read.
            station_count = max(0, 2 * nbar)
            stations: List[float] = []
            i += 1
            while i < n and len(stations) < station_count:
                if block_lines[i].startswith(("Conn Culvert Barrel=", "Connection Culv=",
                                              "Conn Culv Bottom n=")):
                    break
                stations.extend(GeomLateral._parse_fw_floats(
                    block_lines[i], col_width=GeomLateral.FIXED_WIDTH_COLUMN))
                i += 1
            bottom_n = float("nan")
            barrels: List[Dict[str, Any]] = []
            while i < n and block_lines[i].startswith("Conn Culvert Barrel="):
                bparts = block_lines[i].split("=", 1)[1].split(",")
                b_name = bparts[1].strip() if len(bparts) > 1 else ""
                i += 1
                coords = (GeomLateral._parse_fw_floats(block_lines[i], col_width=16,
                                                       expected_count=4)
                          if i < n else [])
                barrels.append({"name": b_name, "coords": coords})
                i += 1
            # trailing culvert metadata
            while i < n and not block_lines[i].startswith(("Connection Culv=", "Conn Culvert Barrel=")) \
                    and block_lines[i].strip():
                if block_lines[i].startswith("Conn Culv Bottom n="):
                    try:
                        bottom_n = float(block_lines[i].split("=", 1)[1].strip())
                    except ValueError:
                        pass
                i += 1

            for b_idx, b in enumerate(barrels):
                us_sta = stations[2 * b_idx] if 2 * b_idx < len(stations) else float("nan")
                ds_sta = stations[2 * b_idx + 1] if 2 * b_idx + 1 < len(stations) else float("nan")
                c = b["coords"]
                rows.append({
                    "CulvertName": name, "GroupIndex": group,
                    "Shape": shape, "ShapeName": GeomLateral.CONN_CULV_SHAPE_NAMES.get(shape),
                    "Span": span, "Rise": rise, "Length": length, "ManningsN": mann,
                    "EntranceLoss": ke, "ExitLoss": kex, "Chart": chart, "Scale": scale,
                    "UpstreamInvert": us_inv, "DownstreamInvert": ds_inv,
                    "NumBarrels": nbar, "BottomN": bottom_n,
                    "BarrelIndex": b_idx + 1, "BarrelName": b["name"],
                    "us_station": us_sta, "ds_station": ds_sta,
                    "us_x": c[0] if len(c) > 0 else float("nan"),
                    "us_y": c[1] if len(c) > 1 else float("nan"),
                    "ds_x": c[2] if len(c) > 2 else float("nan"),
                    "ds_y": c[3] if len(c) > 3 else float("nan"),
                })
            group += 1
        return pd.DataFrame(rows)

    @staticmethod
    @log_call
    def set_connection_culverts(geom_file: Union[str, Path],
                                connection_name: str,
                                culverts: List[Dict[str, Any]]) -> Dict[str, Any]:
        """
        Author (replace) the culvert group(s) on a SA/2D connection, writing the
        ``Connection Culv=`` records with explicit per-barrel GIS endpoint
        coordinates. Verified to compute in HEC-RAS.

        Parameters:
            geom_file: Path to geometry file (.g##). A ``.bak`` backup is created.
            connection_name: Connection (must already exist with a ``Connection Line=``).
            culverts: list of culvert-group dicts, each with::

                {
                  "Shape": 2, "Span": 8.0, "Rise": 6.0, "Length": 60.0,
                  "ManningsN": 0.024, "EntranceLoss": 0.5, "ExitLoss": 1.0,
                  "Chart": 8, "Scale": 1, "Name": "Retrofit Culv",
                  "UpstreamInvert": 539.56, "DownstreamInvert": 539.06,
                  "BottomN": 0.024,                     # optional (-> ManningsN)
                  "barrels": [
                    {"name": "Barrel #1", "us_xy": (x, y), "ds_xy": (x, y),
                     "us_station": 7113.55, "ds_station": 7113.55},  # stations optional
                  ],
                }

                ``Span`` is the width and ``Rise`` the height. For a circular
                culvert give the diameter as ``Span``; ``Rise`` is optional for
                circular and semi-circular shapes.

                If a barrel omits ``us_station``/``ds_station`` they default to the
                arc-length projection of the barrel midpoint onto the connection line.

        Returns:
            dict: {culverts_written, barrels_written, backup_path, length_warnings}
        """
        import math
        geom_file = Path(geom_file)
        if not geom_file.exists():
            raise FileNotFoundError(f"Geometry file not found: {geom_file}")
        if not culverts:
            raise ValueError("Provide at least one culvert group")

        with open(geom_file, "r", encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
        block = GeomLateral._find_connection_block(lines, connection_name)
        if block is None:
            raise ValueError(f"Connection not found: {connection_name}")
        start_idx, end_idx, block_lines, _ = block

        # connection line (for default station projection)
        try:
            conn_xy = GeomLateral.get_connection_line_coords(geom_file, connection_name)
            from shapely.geometry import LineString, Point
            conn_ls = LineString(conn_xy[["X", "Y"]].to_numpy())
        except Exception:
            conn_ls = None

        def fw_coords(pairs):
            return GeomStorage._format_breakline_coord_lines(pairs)[0].rstrip("\n")

        length_warnings: List[str] = []
        new_lines: List[str] = []
        n_barrels_total = 0
        for ci, cv in enumerate(culverts):
            barrels = cv.get("barrels") or []
            if not barrels:
                raise ValueError(f"Culvert group {ci} ('{cv.get('Name','')}') has no barrels")
            shape = int(cv["Shape"])
            span = float(cv["Span"])
            # Circular and semi-circular culverts have one dimension in the file,
            # so Rise may be absent or NaN (as get_connection_culverts returns it).
            rise = cv.get("Rise")
            rise = None if rise is None or math.isnan(float(rise)) else float(rise)
            if rise is None and shape not in (
                    GeomCulvert.CIRCULAR_SHAPE, GeomCulvert.SEMI_CIRCLE_SHAPE):
                raise ValueError(
                    f"Culvert group {ci} ('{cv.get('Name', '')}') is missing Rise")
            first_dim, second_dim = GeomCulvert._dimensions_to_record(shape, span, rise)
            second_text = "" if second_dim is None else second_dim
            length = float(cv["Length"])
            mann = float(cv["ManningsN"])
            ke = float(cv.get("EntranceLoss", 0.5))
            kex = float(cv.get("ExitLoss", 1.0))
            chart = int(cv.get("Chart", 1))
            scale = int(cv.get("Scale", 1))
            us_inv = float(cv["UpstreamInvert"])
            ds_inv = float(cv["DownstreamInvert"])
            name = str(cv.get("Name", f"Culvert #{ci + 1}"))[:12].ljust(12)
            bottom_n = float(cv.get("BottomN", mann))
            nbar = len(barrels)

            # record line (flag field is 0; trailing comma + empty field per HEC-RAS)
            new_lines.append(
                f"Connection Culv={shape},{first_dim},{second_text},{length},{mann},{ke},{kex},"
                f"{chart},{scale},{us_inv},{ds_inv}, {nbar} ,{name}, 0 ,\n")

            # station line (8-char fixed width, one US/DS pair per barrel)
            stations: List[float] = []
            for b in barrels:
                us_xy = tuple(map(float, b["us_xy"]))
                ds_xy = tuple(map(float, b["ds_xy"]))
                if "us_station" in b and "ds_station" in b:
                    us_s, ds_s = float(b["us_station"]), float(b["ds_station"])
                elif conn_ls is not None:
                    mid = ((us_xy[0] + ds_xy[0]) / 2, (us_xy[1] + ds_xy[1]) / 2)
                    us_s = ds_s = float(conn_ls.project(Point(*mid)))
                else:
                    us_s = ds_s = 0.0
                stations.extend([us_s, ds_s])
                # length consistency (HEC-RAS rejects > ~1%)
                glen = math.dist(us_xy, ds_xy)
                if length and abs(glen - length) / length > 0.01:
                    length_warnings.append(
                        f"{name.strip()} barrel '{b.get('name','')}' GIS length "
                        f"{glen:.2f} differs from Length {length:.2f} by "
                        f"{abs(glen - length) / length * 100:.1f}% (>1%; HEC-RAS may reject)")
            new_lines.extend(
                GeomParser.format_fixed_width(
                    stations, column_width=GeomLateral.FIXED_WIDTH_COLUMN,
                    values_per_line=GeomLateral.VALUES_PER_LINE, precision=2))
            # per-barrel record + GIS coordinate line
            for bi, b in enumerate(barrels, start=1):
                bname = str(b.get("name", f"Barrel #{bi}"))
                new_lines.append(f"Conn Culvert Barrel={bi},{bname},2\n")
                us_xy = tuple(map(float, b["us_xy"]))
                ds_xy = tuple(map(float, b["ds_xy"]))
                new_lines.append(fw_coords([us_xy, ds_xy]) + "\n")
            new_lines.append(f"Conn Culv Bottom n={bottom_n}\n")
            n_barrels_total += nbar

        # shared HTab lines (once, after all groups) + trailing blank
        new_lines.append("Conn HTab FreeFlow Pts= 100 \n")
        new_lines.append("Conn HTab Sub Flow Curves= 60 \n")
        new_lines.append("Conn HTab Sub Flow Pts= 50 \n")
        new_lines.append("\n")

        # locate insertion / replacement range within the block (absolute indices)
        abs_lines = lines
        first_culv = None
        for bi, bl in enumerate(block_lines):
            if bl.startswith("Connection Culv="):
                first_culv = start_idx + bi
                break
        if first_culv is not None:
            # Replace ONLY the culvert section: from the first Connection Culv= up
            # to the first line that is a different record. Consume culvert keys,
            # their numeric station/coordinate continuation lines, and blanks.
            # BOUNDED by end_idx and the connection terminator so a connection that
            # lacks a trailing Conn Outlet Rating Curve= (or a legacy
            # "SA/2D Area Conn=" block, or a following Conn BR:/Storage Area/River
            # Reach) cannot be swept up and deleted.
            culv_keys = ("Connection Culv=", "Conn Culvert Barrel=",
                         "Conn Culv Bottom n=", "Conn HTab")
            j = first_culv
            while j < end_idx:
                ln = abs_lines[j]
                if ln.startswith(culv_keys):
                    j += 1
                    continue
                if ln.strip() == "":  # blank within / trailing the culvert section
                    j += 1
                    continue
                if j != first_culv and GeomLateral._is_connection_block_terminator(ln):
                    break
                if "=" in ln and not ln[:1].isspace():  # a different record key -> stop
                    break
                # numeric station/coordinate continuation line (no key)
                j += 1
            replace_start, replace_end = first_culv, j
        else:
            # insert before Conn Outlet Rating Curve= (else end of block)
            ins = None
            for bi, bl in enumerate(block_lines):
                if bl.startswith("Conn Outlet Rating Curve="):
                    ins = start_idx + bi
                    break
            if ins is None:
                ins = end_idx
            replace_start, replace_end = ins, ins

        backup_path = geom_file.with_suffix(geom_file.suffix + ".bak")
        backup_path.write_text("".join(lines), encoding="utf-8")
        out_lines = abs_lines[:replace_start] + new_lines + abs_lines[replace_end:]
        GeomLateral._stamp_connection(out_lines, start_idx)
        _write_ras_text(geom_file, "".join(out_lines), encoding="utf-8")

        return {
            "culverts_written": len(culverts),
            "barrels_written": n_barrels_total,
            "backup_path": str(backup_path),
            "length_warnings": length_warnings,
        }

    @staticmethod
    @log_call
    def get_connection_profile(geom_file: Union[str, Path],
                              connection_name: str) -> pd.DataFrame:
        """
        Extract dam/weir crest profile for a SA/2D connection.

        Parameters:
            geom_file (Union[str, Path]): Path to geometry file
            connection_name (str): Connection name

        Returns:
            pd.DataFrame: DataFrame with columns:
                - Station (float): Station along weir
                - Elevation (float): Weir crest elevation

        Raises:
            FileNotFoundError: If geometry file doesn't exist
            ValueError: If connection not found

        Example:
            >>> profile = GeomLateral.get_connection_profile("model.g01", "Dam Embankment")
            >>> print(f"Weir crest has {len(profile)} points")
        """
        geom_file = Path(geom_file)

        if not geom_file.exists():
            raise FileNotFoundError(f"Geometry file not found: {geom_file}")

        try:
            with open(geom_file, 'r', encoding='utf-8', errors='replace') as f:
                lines = f.readlines()

            block = GeomLateral._find_connection_block(lines, connection_name)
            if block is None:
                raise ValueError(f"Connection not found: {connection_name}")

            _, _, block_lines, _ = block
            marker = GeomLateral._find_connection_profile_marker(block_lines)
            if marker is None:
                raise ValueError(f"Weir profile not found for connection {connection_name}")

            marker_idx, _, count = marker
            df = GeomLateral._parse_paired_data(block_lines, marker_idx + 1, count)

            logger.debug(f"Extracted {len(df)} weir profile points for connection {connection_name}")
            return df

        except FileNotFoundError:
            raise
        except ValueError:
            raise
        except Exception as e:
            logger.error(f"Error reading connection profile: {str(e)}")
            raise IOError(f"Failed to read connection profile: {str(e)}")

    @staticmethod
    @log_call
    def set_connection_profile(
        geom_file: Union[str, Path],
        connection_name: str,
        sta_elev_df: pd.DataFrame,
        create_backup: bool = True,
    ) -> Optional[Path]:
        """
        Write the dam/weir crest station-elevation profile for a connection.

        Supports both modern ``Connection=`` blocks with ``Conn Weir SE=``
        records and legacy ``SA/2D Area Conn=`` blocks with
        ``#Conn Weir Sta/Elev=`` records.

        Parameters:
            geom_file: Path to geometry file
            connection_name: Connection name
            sta_elev_df: DataFrame with Station and Elevation columns
            create_backup: Create a .bak backup before writing (default True)

        Returns:
            Optional[Path]: Backup path when create_backup=True, else None

        Raises:
            FileNotFoundError: If geometry file doesn't exist
            ValueError: If the connection/profile or required columns are missing
        """
        geom_file = Path(geom_file)

        if not geom_file.exists():
            raise FileNotFoundError(f"Geometry file not found: {geom_file}")

        if not {'Station', 'Elevation'}.issubset(sta_elev_df.columns):
            raise ValueError("sta_elev_df must contain Station and Elevation columns")
        if sta_elev_df.empty:
            raise ValueError("sta_elev_df must contain at least one station/elevation row")

        try:
            with open(geom_file, 'r', encoding='utf-8', errors='replace') as f:
                lines = f.readlines()

            block = GeomLateral._find_connection_block(lines, connection_name)
            if block is None:
                raise ValueError(f"Connection not found: {connection_name}")

            start_idx, end_idx, block_lines, _ = block
            marker = GeomLateral._find_connection_profile_marker(block_lines)
            if marker is None:
                raise ValueError(f"Weir profile not found for connection {connection_name}")

            marker_idx, keyword, _ = marker
            profile_idx = start_idx + marker_idx
            data_start = profile_idx + 1
            data_end = data_start
            while data_end < end_idx and '=' not in lines[data_end] \
                    and not lines[data_end].startswith("Conn Gate Name"):
                data_end += 1

            values = []
            for _, row in sta_elev_df.iterrows():
                values.extend([float(row['Station']), float(row['Elevation'])])

            new_data_lines = GeomLateral._format_profile_values(
                values,
                column_width=GeomLateral.FIXED_WIDTH_COLUMN,
                values_per_line=GeomLateral.VALUES_PER_LINE,
            )

            line_ending = '\n' if lines[profile_idx].endswith('\n') else ''
            if keyword == "Conn Weir SE":
                lines[profile_idx] = f"Conn Weir SE= {len(sta_elev_df)} {line_ending}"
            else:
                lines[profile_idx] = f"#Conn Weir Sta/Elev= {len(sta_elev_df)}{line_ending}"

            lines[data_start:data_end] = new_data_lines
            GeomLateral._stamp_connection(lines, start_idx)
            return GeomParser.safe_write_geometry(geom_file, lines, create_backup=create_backup)

        except FileNotFoundError:
            raise
        except ValueError:
            raise
        except Exception as e:
            logger.error(f"Error writing connection profile: {str(e)}")
            raise IOError(f"Failed to write connection profile: {str(e)}")

    @staticmethod
    @log_call
    def set_connection(
        geom_file: Union[str, Path],
        connection_name: str,
        coordinates: List[Tuple[float, float]],
        upstream_area: str,
        downstream_area: str,
        *,
        routing_type: int = 1,
        weir_width: Optional[float] = None,
        weir_coef: Optional[float] = None,
        crest_profile: Optional[pd.DataFrame] = None,
        allow_defaults: bool = False,
        overflow_method_2d: bool = True,
        create_backup: bool = True,
    ) -> Optional[Path]:
        """
        Create or replace a SA/2D connection block in a geometry file.

        Parameters:
            geom_file: Path to geometry file
            connection_name: Connection name
            coordinates: List of (x, y) tuples defining the connection line
            upstream_area: Upstream storage/2D area name
            downstream_area: Downstream storage/2D area name
            routing_type: Routing type (1 = 2D structure, default)
            weir_width: Explicit positive weir width in model units.
            weir_coef: Explicit positive weir discharge coefficient.
            crest_profile: Explicit Station/Elevation DataFrame.
            allow_defaults: Opt into width=100, coefficient=3 and a flat zero
                crest for missing physical inputs. Defaults are recorded in
                Connection Desc and exposed by get_connection_data.
            overflow_method_2d: Use 2D overflow method (default True)
            create_backup: Create .bak backup before writing (default True)

        Returns:
            Optional[Path]: Backup path when create_backup=True, else None

        Raises:
            FileNotFoundError: If geometry file doesn't exist
            ValueError: If coordinates are empty
        """
        geom_file = Path(geom_file)

        if not geom_file.exists():
            raise FileNotFoundError(f"Geometry file not found: {geom_file}")
        if not coordinates or len(coordinates) < 2:
            raise ValueError("coordinates must contain at least 2 (x, y) points")

        # Validate all physical inputs before backups or geometry mutation.
        for name in (connection_name, upstream_area, downstream_area):
            GeomLateral._pad_name(name)
        if any(
            len(pair) != 2 or not all(math.isfinite(float(v)) for v in pair)
            for pair in coordinates
        ):
            raise ValueError("coordinates must contain finite (x, y) pairs")
        if any(
            len(f"{float(v):16.0f}") > GeomLateral.CONN_LINE_COLUMN
            for pair in coordinates
            for v in pair
        ):
            raise ValueError("coordinate exceeds native fixed-width capacity")
        if sum(math.dist(a, b) for a, b in zip(coordinates, coordinates[1:])) <= 0:
            raise ValueError("Connection line must have positive length")
        defaults_used = []
        if weir_width is None:
            if not allow_defaults:
                raise ValueError(
                    "Explicit weir_width is required (or allow_defaults=True)"
                )
            weir_width = 100.0
            defaults_used.append("WeirWidth")
        if weir_coef is None:
            if not allow_defaults:
                raise ValueError(
                    "Explicit weir_coef is required (or allow_defaults=True)"
                )
            weir_coef = 3.0
            defaults_used.append("WeirCoefficient")
        if any(
            not math.isfinite(float(v)) or float(v) <= 0
            for v in (weir_width, weir_coef)
        ):
            raise ValueError("Weir width and coefficient must be finite and positive")
        if crest_profile is None:
            if not allow_defaults:
                raise ValueError(
                    "Explicit crest_profile is required (or allow_defaults=True)"
                )
            crest_profile = pd.DataFrame(
                {"Station": [0.0, 1.0], "Elevation": [0.0, 0.0]}
            )
            defaults_used.append("CrestProfile(flat_zero_elevation)")
        if not isinstance(crest_profile, pd.DataFrame) or not {
            "Station",
            "Elevation",
        } <= set(crest_profile):
            raise ValueError(
                "crest_profile must be a DataFrame with Station and Elevation"
            )
        profile_values = crest_profile[["Station", "Elevation"]].to_numpy(dtype=float)
        if len(profile_values) < 2 or any(
            not math.isfinite(v) for pair in profile_values for v in pair
        ):
            raise ValueError(
                "crest_profile requires at least two finite station/elevation pairs"
            )
        stations = profile_values[:, 0]
        if stations[0] < 0 or any(b <= a for a, b in zip(stations, stations[1:])):
            raise ValueError(
                "crest_profile stations must be nonnegative and strictly increasing"
            )
        if any(
            len(f"{int(round(v)):8d}") > GeomLateral.FIXED_WIDTH_COLUMN
            for pair in profile_values
            for v in pair
        ):
            raise ValueError("crest_profile value exceeds native fixed-width capacity")

        # Validate the native serialized values, not only their Python inputs.
        # Fixed-width rounding can collapse positive segments or crest stations.
        coord_lines = GeomStorage._format_breakline_coord_lines(coordinates)
        serialized_xy = [
            v
            for line in coord_lines
            for v in GeomParser.parse_fixed_width(line, GeomLateral.CONN_LINE_COLUMN)
        ]
        serialized_coords = list(zip(serialized_xy[::2], serialized_xy[1::2]))
        if len(serialized_coords) != len(coordinates) or any(
            math.dist(a, b) > 0 and math.dist(sa, sb) <= 0
            for a, b, sa, sb in zip(
                coordinates, coordinates[1:], serialized_coords, serialized_coords[1:]
            )
        ):
            raise ValueError(
                "coordinates lose positive segment length at native fixed-width precision"
            )
        profile_lines = GeomLateral._format_profile_values(
            profile_values.flatten().tolist()
        )
        serialized_profile = [
            v
            for line in profile_lines
            for v in GeomParser.parse_fixed_width(line, GeomLateral.FIXED_WIDTH_COLUMN)
        ]
        serialized_stations = serialized_profile[::2]
        if len(serialized_stations) != len(stations) or any(
            b <= a for a, b in zip(serialized_stations, serialized_stations[1:])
        ):
            raise ValueError(
                "crest_profile stations lose ordering at native fixed-width precision"
            )

        try:
            with open(geom_file, 'r', encoding='utf-8', errors='replace') as f:
                lines = f.readlines()

            area_names = GeomLateral._storage_area_type_map(lines)
            for area in (upstream_area, downstream_area):
                if area not in area_names:
                    raise ValueError(
                        f"Named connection endpoint does not exist: {area}"
                    )

            new_block = GeomLateral._build_connection_block(
                connection_name,
                coordinates,
                upstream_area,
                downstream_area,
                routing_type=routing_type,
                weir_width=weir_width,
                weir_coef=weir_coef,
                overflow_method_2d=overflow_method_2d,
            )
            new_block[1] = (
                "Connection Desc=ras-commander DefaultsUsed:"
                + ";".join(defaults_used)
                + "\n"
            )
            marker = GeomLateral._find_connection_profile_marker(new_block)
            profile_start = marker[0]
            new_block[profile_start : profile_start + 2] = [
                f"Conn Weir SE= {len(profile_values)} \n"
            ] + profile_lines

            existing = GeomLateral._find_connection_block(lines, connection_name)
            if existing is not None:
                start_idx, end_idx, old_block, _ = existing
                old_stamp = next(
                    (line for line in old_block if line.startswith("Connection Last Edited Time=")),
                    None,
                )
                if old_stamp is not None:
                    new_block.insert(2, old_stamp)
            else:
                start_idx = end_idx = GeomLateral._connection_insert_index(lines)
            GeomLateral._stamp_connection(new_block, 0)
            lines[start_idx:end_idx] = new_block

            return GeomParser.safe_write_geometry(geom_file, lines, create_backup=create_backup)

        except FileNotFoundError:
            raise
        except ValueError:
            raise
        except Exception as e:
            logger.error(f"Error writing connection: {str(e)}")
            raise IOError(f"Failed to write connection: {str(e)}")

    @staticmethod
    @log_call
    def get_connection_gates(geom_file: Union[str, Path],
                            connection_name: str) -> pd.DataFrame:
        """
        Extract gate definitions for a SA/2D connection.

        Parameters:
            geom_file (Union[str, Path]): Path to geometry file
            connection_name (str): Connection name

        Returns:
            pd.DataFrame: DataFrame with gate parameters including:
                - GateName, Width, Height, InvertElevation, etc.

        Raises:
            FileNotFoundError: If geometry file doesn't exist
            ValueError: If connection not found or has no gates

        Example:
            >>> gates = GeomLateral.get_connection_gates("model.g01", "Dam Outlet")
            >>> print(f"Found {len(gates)} gates")
        """
        geom_file = Path(geom_file)

        if not geom_file.exists():
            raise FileNotFoundError(f"Geometry file not found: {geom_file}")

        try:
            with open(geom_file, 'r', encoding='utf-8', errors='replace') as f:
                lines = f.readlines()

            block = GeomLateral._find_connection_block(lines, connection_name)
            if block is None:
                raise ValueError(f"Connection not found: {connection_name}")

            _, _, block_lines, _ = block
            gates = []
            i = 1
            while i < len(block_lines):
                line = block_lines[i]

                if line.startswith("Conn Gate Name"):
                    if i + 1 < len(block_lines):
                        gate_line = block_lines[i + 1]
                        parts = [p.strip() for p in gate_line.split(',')]

                        gate_data = {
                            'GateName': parts[0] if len(parts) > 0 else None,
                            'Width': GeomLateral._parse_optional_float(parts[1]) if len(parts) > 1 else None,
                            'Height': GeomLateral._parse_optional_float(parts[2]) if len(parts) > 2 else None,
                            'InvertElevation': GeomLateral._parse_optional_float(parts[3]) if len(parts) > 3 else None,
                            'GateCoefficient': GeomLateral._parse_optional_float(parts[4]) if len(parts) > 4 else None,
                            'ExpansionTop': GeomLateral._parse_optional_float(parts[5]) if len(parts) > 5 else None,
                            'ExpansionOrifice': GeomLateral._parse_optional_float(parts[6]) if len(parts) > 6 else None,
                            'ExpansionHydraulic': GeomLateral._parse_optional_float(parts[7]) if len(parts) > 7 else None,
                            'GateType': GeomLateral._parse_optional_float(parts[8]) if len(parts) > 8 else None,
                            'WeirCoefficient': GeomLateral._parse_optional_float(parts[9]) if len(parts) > 9 else None,
                            'IsOgee': GeomLateral._parse_optional_int(parts[10]) if len(parts) > 10 else None,
                            'SpillwayHeight': GeomLateral._parse_optional_float(parts[11]) if len(parts) > 11 else None,
                            'DesignHead': GeomLateral._parse_optional_float(parts[12]) if len(parts) > 12 else None,
                            'NumOpenings': GeomLateral._parse_optional_int(parts[13]) if len(parts) > 13 else 0,
                            'OpeningStations': [],
                        }

                        num_openings = gate_data['NumOpenings'] or 0
                        station_idx = i + 2
                        opening_stations = []
                        while (
                            num_openings > 0
                            and len(opening_stations) < num_openings
                            and station_idx < len(block_lines)
                            and '=' not in block_lines[station_idx]
                        ):
                            opening_stations.extend(
                                GeomParser.parse_fixed_width(
                                    block_lines[station_idx],
                                    GeomLateral.FIXED_WIDTH_COLUMN,
                                )
                            )
                            station_idx += 1
                        gate_data['OpeningStations'] = opening_stations[:num_openings]

                        gates.append(gate_data)
                        i = station_idx
                        continue

                i += 1

            if not gates:
                raise ValueError(f"No gates found for connection {connection_name}")

            df = pd.DataFrame(gates)
            logger.debug(f"Extracted {len(df)} gates for connection {connection_name}")
            return df

        except FileNotFoundError:
            raise
        except ValueError:
            raise
        except Exception as e:
            logger.error(f"Error reading connection gates: {str(e)}")
            raise IOError(f"Failed to read connection gates: {str(e)}")

    @staticmethod
    @log_call
    def set_connection_gates(
        geom_file: Union[str, Path],
        connection_name: str,
        gates,
        create_backup: bool = True,
    ) -> Optional[Path]:
        """
        Write gate definitions into an existing connection block.

        Parameters:
            geom_file: Path to geometry file
            connection_name: Connection name (must already exist)
            gates (pandas.DataFrame or list[dict]): DataFrame or list of dicts with gate parameters:
                GateName, Width, Height, InvertElevation, GateCoefficient,
                NumOpenings, OpeningStations
            create_backup: Create .bak backup before writing (default True)

        Returns:
            Optional[Path]: Backup path when create_backup=True, else None

        Raises:
            FileNotFoundError: If geometry file doesn't exist
            ValueError: If connection not found or gates are empty
        """
        geom_file = Path(geom_file)

        if not geom_file.exists():
            raise FileNotFoundError(f"Geometry file not found: {geom_file}")

        try:
            with open(geom_file, 'r', encoding='utf-8', errors='replace') as f:
                lines = f.readlines()

            block = GeomLateral._find_connection_block(lines, connection_name)
            if block is None:
                raise ValueError(f"Connection not found: {connection_name}")

            start_idx, end_idx, block_lines, _ = block

            gate_start = None
            gate_end = None
            for bi, bline in enumerate(block_lines):
                if bline.startswith("Conn Gate Name"):
                    if gate_start is None:
                        gate_start = bi
                elif bline.startswith("Conn Outlet Rating Curve="):
                    gate_end = bi
                    break

            new_gate_lines = GeomLateral._format_gate_block(gates)

            if gate_start is not None:
                abs_gate_start = start_idx + gate_start
                abs_gate_end = start_idx + (gate_end if gate_end is not None else len(block_lines))
                lines[abs_gate_start:abs_gate_end] = new_gate_lines
            else:
                insert_before = None
                for bi, bline in enumerate(block_lines):
                    if bline.startswith("Conn Outlet Rating Curve="):
                        insert_before = start_idx + bi
                        break
                if insert_before is None:
                    insert_before = end_idx
                lines[insert_before:insert_before] = new_gate_lines

            GeomLateral._stamp_connection(lines, start_idx)
            return GeomParser.safe_write_geometry(geom_file, lines, create_backup=create_backup)

        except FileNotFoundError:
            raise
        except ValueError:
            raise
        except Exception as e:
            logger.error(f"Error writing connection gates: {str(e)}")
            raise IOError(f"Failed to write connection gates: {str(e)}")

    @staticmethod
    @log_call
    def delete_connection(
        geom_file: Union[str, Path],
        connection_name: str,
        create_backup: bool = True,
    ) -> Optional[Path]:
        """
        Remove a connection block entirely from a geometry file.

        References are checked before anything is written. The method reads the
        plan files beside the geometry that share its project name and use this
        geometry, and the unsteady flow files those plans reference. It raises
        when an unsteady ``Boundary Location=`` names the connection in its
        structure field (remove it with :meth:`RasUnsteady.delete_boundary`) or
        a plan ``Breach Loc=`` names it. Plan and unsteady files are not edited.

        ``BEGIN DESCRIPTION`` ... ``END DESCRIPTION`` text is never read as
        records; an unterminated description raises before writing. The
        geometry is rewritten with CRLF line endings, so an LF or mixed-ending
        file comes back as CRLF; every other line keeps its text, including
        bytes that are not UTF-8. The written file must equal the expected
        lines exactly, or the original is restored and ``IOError`` is raised.

        Parameters:
            geom_file: Path to geometry file
            connection_name: Connection name to delete
            create_backup: Create .bak backup before writing (default True)

        Returns:
            Optional[Path]: Backup path when create_backup=True, else None

        Raises:
            FileNotFoundError: If geometry file doesn't exist
            ValueError: If the connection is not found or not unique, a
                description is unterminated, or a plan or unsteady flow record
                references the connection
            IOError: If the write fails or differs from the expected lines
        """
        from ._node_delete import visible_records, write_geometry_exactly

        geom_file = Path(geom_file)

        if not geom_file.exists():
            raise FileNotFoundError(f"Geometry file not found: {geom_file}")

        try:
            with open(geom_file, 'r', encoding='utf-8', errors='surrogateescape') as f:
                lines = f.readlines()

            # Description text is never read as records (it is blanked, indices kept).
            visible = visible_records(lines, geom_file)
            matches = [
                block for block in GeomLateral._iter_connection_blocks(visible)
                if GeomLateral._connection_name_matches(block[3], connection_name)
            ]
            if not matches:
                raise ValueError(f"Connection not found: {connection_name}")
            if len(matches) > 1:
                raise ValueError(f"Multiple connection blocks named {connection_name}")
            start_idx, end_idx, _, header = matches[0]

            GeomLateral._raise_if_connection_referenced(geom_file, header['Name'])

            del lines[start_idx:end_idx]
            return write_geometry_exactly(geom_file, lines, create_backup=create_backup)

        except FileNotFoundError:
            raise
        except ValueError:
            raise
        except Exception as e:
            logger.error(f"Error deleting connection: {str(e)}")
            raise IOError(f"Failed to delete connection: {str(e)}")

    @staticmethod
    def _raise_if_connection_referenced(geom_file: Path, name: str) -> None:
        """Raise when a plan or unsteady file bound to the geometry names a connection.

        The connection name is field 5 (index 4) of an unsteady
        ``Boundary Location=`` and of a plan ``Breach Loc=``, as the HEC-RAS
        example projects write them.
        """
        plans = GeomLateral._plans_for_geometry(geom_file)
        files = [(plan, "Breach Loc") for plan, _ in plans]
        files += [(unsteady, "Boundary Location")
                  for unsteady in sorted({u for _, u in plans if u is not None and u.is_file()})]
        references = []
        for model_file, key in files:
            for number, text in enumerate(GeomLateral._read_model_lines(model_file)[1], 1):
                record, separator, payload = text.partition("=")
                if not separator or record != key:
                    continue
                parts = [part.replace("\x00", "").strip() for part in payload.split(",")]
                if parts[4:5] == [name]:
                    references.append(f"{model_file.name} line {number}: {key}")
        if references:
            raise ValueError(
                f"Plan or unsteady flow records reference connection {name!r}: "
                f"{'; '.join(references)}. Remove them before deleting the connection "
                "(RasUnsteady.delete_boundary for a boundary condition)."
            )

    @staticmethod
    @log_call
    def set_connection_profile_from_terrain(
        geom_file: Union[str, Path],
        connection_name: str,
        rasmap_path: Union[str, Path],
        geom_hdf_path: Union[str, Path],
        *,
        create_backup: bool = True,
    ) -> pd.DataFrame:
        """
        Sample terrain along the connection line and write as weir crest profile.

        Chains ``get_connection_line_coords()`` ->
        ``RasTerrainMod.get_terrain_profile()`` ->
        ``set_connection_profile()``.

        Parameters:
            geom_file: Path to geometry file
            connection_name: Connection name
            rasmap_path: Path to .rasmap file (for terrain layer discovery)
            geom_hdf_path: Path to geometry HDF file
            create_backup: Create .bak backup before writing (default True)

        Returns:
            pd.DataFrame: The sampled terrain profile (Station, Elevation)

        Raises:
            FileNotFoundError: If geometry file doesn't exist
            ValueError: If connection not found or has no line data
        """
        from ..RasTerrainMod import RasTerrainMod

        coords_df = GeomLateral.get_connection_line_coords(geom_file, connection_name)
        coords = list(zip(coords_df['X'].tolist(), coords_df['Y'].tolist()))

        profile_df = RasTerrainMod.get_terrain_profile(
            rasmap_path,
            geom_hdf_path,
            coords,
        )

        GeomLateral.set_connection_profile(
            geom_file,
            connection_name,
            profile_df,
            create_backup=create_backup,
        )

        return profile_df

    # ------------------------------------------------------------------
    # Bridge connection sub-record helpers (Conn BR:)
    # ------------------------------------------------------------------

    @staticmethod
    def _whole_number(value: Any, label: str, minimum: int = 0) -> int:
        """Return a count or index as int, or raise ValueError."""
        number = GeomBridge._parse_optional_float(value)
        if number is None or not number.is_integer() or number < minimum:
            raise ValueError(f"{label} must be a whole number of at least {minimum}, got {value!r}")
        return int(number)

    @staticmethod
    def _bridge_record_starts(block_lines: List[str], record: str) -> List[int]:
        """Return the index of each ``Conn BR: <record>`` line, ignoring spaces."""
        key = f"Conn BR: {record}".replace(' ', '')
        # The added comma finds a header that ends after its side, without a point count.
        return [
            i for i, line in enumerate(block_lines)
            if f"{''.join(line.split())},".startswith(key)
        ]

    @staticmethod
    def _read_bridge_vectors(
        block_lines: List[str], start: int, header: str, counts: Sequence[int], blanks: Sequence[int] = ()
    ) -> Tuple[List[List[float]], int]:
        """Read the vectors of a bridge record, one per point count. Returns (vectors, next_idx).

        Raises ValueError when the point counts and the data disagree: values after
        the count, a blank value (except in the vectors numbered in ``blanks``), or
        data rows after the last vector.
        """
        width, per_line = GeomLateral.FIXED_WIDTH_COLUMN, GeomLateral.VALUES_PER_LINE
        header = header.strip()
        vectors = []
        for number, count in enumerate(counts):
            values, end = GeomBridge._read_fixed_width_values(block_lines, start, count)
            for row, line in enumerate(block_lines[start:end]):
                if line[min(count - row * per_line, per_line) * width:].strip():
                    raise ValueError(f"More data than the point counts of {header!r}")
            if number not in blanks and not all(math.isfinite(value) for value in values):
                raise ValueError(f"Less data than the point counts of {header!r}")
            vectors.append(values)
            start = end

        following = next((line for line in block_lines[start:] if line.strip()), '=')
        if '=' not in following and ':' not in following:
            raise ValueError(f"More data than the point counts of {header!r}")
        return vectors, start

    @staticmethod
    def _parse_conn_br_deck(block_lines: List[str], start_idx: int) -> Tuple[Dict[str, Any], int]:
        """Parse Conn BR: Deck header and endpoint data. Returns (deck_dict, next_idx)."""
        i = start_idx
        deck: Dict[str, Any] = {
            'Distance': 0.0, 'Width': 0.0, 'WeirCoef': 0.0, 'Skew': 0.0,
            'NumUp': 0, 'NumDn': 0, 'MinLoCord': None, 'MaxHiCord': None,
            'MaxSubmerge': 0.0, 'IsOgee': 0,
        }

        params = block_lines[i + 1] if i + 1 < len(block_lines) else ''
        parts = [p.strip() for p in params.split(',')]
        if len(parts) < 6 or any(p and GeomLateral._parse_optional_float(p) is None for p in parts[:6]):
            raise ValueError(f"Expected the deck values after {block_lines[i].strip()!r}, got {params.strip()!r}")
        deck['Distance'] = GeomLateral._parse_optional_float(parts[0]) or 0.0
        deck['Width'] = GeomLateral._parse_optional_float(parts[1]) or 0.0
        deck['WeirCoef'] = GeomLateral._parse_optional_float(parts[2]) or 0.0
        deck['Skew'] = GeomLateral._parse_optional_float(parts[3]) or 0.0
        deck['NumUp'] = GeomLateral._whole_number(parts[4] or 0, "Deck NumUp")
        deck['NumDn'] = GeomLateral._whole_number(parts[5] or 0, "Deck NumDn")
        if len(parts) > 6: deck['MinLoCord'] = GeomLateral._parse_optional_float(parts[6])
        if len(parts) > 7: deck['MaxHiCord'] = GeomLateral._parse_optional_float(parts[7])
        if len(parts) > 8 and parts[8]: deck['MaxSubmerge'] = GeomLateral._parse_optional_float(parts[8]) or 0.0
        if len(parts) > 9: deck['IsOgee'] = GeomLateral._parse_optional_int(parts[9]) or 0

        # Station, high chord and low chord are separate vectors for each face.
        # HEC-RAS leaves a low chord blank where there is none.
        vectors, i = GeomLateral._read_bridge_vectors(
            block_lines, i + 2, params, [deck['NumUp']] * 3 + [deck['NumDn']] * 3, blanks=(2, 5)
        )
        deck['Points'] = [
            {'Location': location, 'Station': station, 'Elevation': elevation, 'LowChord': low_chord}
            for location, face in (('upstream', vectors[:3]), ('downstream', vectors[3:]))
            for station, elevation, low_chord in zip(*face)
        ]
        return deck, i

    @staticmethod
    def _parse_conn_br_pairs(block_lines: List[str], start_idx: int) -> Tuple[int, List[float], int]:
        """Parse a Conn BR: SE= or Mann= record. Returns (pair_count, values, next_idx)."""
        header = block_lines[start_idx].strip()
        fields = [f.strip() for f in header.split('=', 1)[1].split(',')]
        count = GeomLateral._whole_number(''.join(fields[1:2]) or 0, f"Point count of {header!r}")
        (values,), end = GeomLateral._read_bridge_vectors(block_lines, start_idx + 1, header, [count * 2])
        return count, values, end

    @staticmethod
    def _parse_conn_br_xs(block_lines: List[str], prefix: str, side: int) -> Optional[Dict[str, Any]]:
        """Parse the BR or XS SE= record of a side, with bank stations and Manning's n."""
        def first(table):
            return GeomLateral._bridge_record_starts(block_lines, f"{prefix} {table}={side},")[:1]

        xs_data = None
        for i in first("SE"):
            count, values, _ = GeomLateral._parse_conn_br_pairs(block_lines, i)
            xs_data = {'Side': side, 'Prefix': prefix, 'NumPoints': count,
                       'Stations': values[0::2], 'Elevations': values[1::2],
                       'BankStationLeft': None, 'BankStationRight': None, 'ManningsN': []}
            for j in first("Bank Stations"):
                banks = [GeomLateral._parse_optional_float(f) for f in block_lines[j].split(',')[1:3]]
                xs_data['BankStationLeft'], xs_data['BankStationRight'] = (banks + [None, None])[:2]
            for j in first("Mann"):
                _, values, _ = GeomLateral._parse_conn_br_pairs(block_lines, j)
                xs_data['ManningsN'] = list(zip(values[0::2], values[1::2]))
        return xs_data

    @staticmethod
    def _parse_conn_br_pier(block_lines: List[str], start_idx: int) -> Tuple[Dict[str, Any], int]:
        """Parse one Conn BR: Pier record. Returns (pier_dict, next_idx)."""
        parts = [p.strip() for p in block_lines[start_idx].split('=', 1)[1].split(',')]
        pier: Dict[str, Any] = {
            'Skew': GeomLateral._parse_optional_float(parts[0]) if len(parts) > 0 else None,
            'UpstreamStation': GeomLateral._parse_optional_float(parts[1]) if len(parts) > 1 else None,
            'NumUpstreamPoints': GeomLateral._whole_number((parts[2] if len(parts) > 2 else 0) or 0, "Pier NumUp"),
            'DownstreamStation': GeomLateral._parse_optional_float(parts[3]) if len(parts) > 3 else None,
            'NumDownstreamPoints': GeomLateral._whole_number((parts[4] if len(parts) > 4 else 0) or 0, "Pier NumDn"),
        }
        up, down = pier['NumUpstreamPoints'], pier['NumDownstreamPoints']
        vectors, i = GeomLateral._read_bridge_vectors(
            block_lines, start_idx + 1, block_lines[start_idx], [up, up, down, down]
        )
        pier.update(zip(GeomLateral.BRIDGE_PIER_VECTORS, vectors))
        return pier, i

    @staticmethod
    def _parse_bridge_subrecords(block_lines: List[str]) -> Dict[str, Any]:
        """Parse all Conn BR: sub-records in a connection block into a structured dict."""
        # HEC-RAS versions add record types (for example "BR Skew"), so read each
        # record by its keyword, not by its position, and pass over the others.
        def starts(record):
            return GeomLateral._bridge_record_starts(block_lines, record)

        def first_fields(record):
            for i in starts(record):
                return [p.strip() for p in block_lines[i].split('=', 1)[1].split(',')]
            return None

        decks = starts(GeomLateral.BRIDGE_DECK_RECORD)
        return {
            'bridge_params': first_fields("Bridge="),
            'deck': GeomLateral._parse_conn_br_deck(block_lines, decks[0])[0] if decks else None,
            'bridge_xs': [GeomLateral._parse_conn_br_xs(block_lines, "BR", side) for side in (1, 2)],
            'piers': [
                {'PierIndex': number, **GeomLateral._parse_conn_br_pier(block_lines, i)[0]}
                for number, i in enumerate(starts(GeomLateral.BRIDGE_PIER_RECORD), 1)
            ],
            'coefficients': first_fields("BR Coef="),
            'approach_xs': [GeomLateral._parse_conn_br_xs(block_lines, "XS", side) for side in (1, 2)],
        }

    # ------------------------------------------------------------------
    # Bridge connection public read methods
    # ------------------------------------------------------------------

    @staticmethod
    @log_call
    def get_bridge_data(
        geom_file: Union[str, Path],
        connection_name: str,
    ) -> Dict[str, Any]:
        """
        Extract all bridge sub-record data for a connection.

        Parameters:
            geom_file: Path to geometry file
            connection_name: Connection name

        Returns:
            dict with keys: bridge_params, deck, bridge_xs, piers, coefficients, approach_xs

        Raises:
            FileNotFoundError: If geometry file doesn't exist
            ValueError: If connection not found or has no bridge sub-records
        """
        geom_file = Path(geom_file)
        if not geom_file.exists():
            raise FileNotFoundError(f"Geometry file not found: {geom_file}")

        try:
            with open(geom_file, 'r', encoding='utf-8', errors='replace') as f:
                lines = f.readlines()

            block = GeomLateral._find_connection_block(lines, connection_name)
            if block is None:
                raise ValueError(f"Connection not found: {connection_name}")

            _, _, block_lines, _ = block
            data = GeomLateral._parse_bridge_subrecords(block_lines)

            if data['bridge_params'] is None:
                raise ValueError(f"No bridge sub-records for connection {connection_name}")

            return data

        except FileNotFoundError:
            raise
        except ValueError:
            raise
        except Exception as e:
            logger.error(f"Error reading bridge data: {str(e)}")
            raise IOError(f"Failed to read bridge data: {str(e)}")

    @staticmethod
    @log_call
    def get_bridge_deck(
        geom_file: Union[str, Path],
        connection_name: str,
    ) -> pd.DataFrame:
        """
        Extract deck geometry for a bridge connection.

        Parameters:
            geom_file: Path to geometry file
            connection_name: Connection name

        Returns:
            pd.DataFrame with columns: Location, Station, Elevation, LowChord.
            LowChord is NaN where the file leaves it blank.

        Raises:
            FileNotFoundError: If geometry file doesn't exist
            ValueError: If connection or deck not found
        """
        data = GeomLateral.get_bridge_data(geom_file, connection_name)
        deck = data.get('deck')
        if deck is None or not deck.get('Points'):
            raise ValueError(f"No deck data for connection {connection_name}")

        return pd.DataFrame(deck['Points'])

    @staticmethod
    @log_call
    def get_bridge_piers(
        geom_file: Union[str, Path],
        connection_name: str,
    ) -> pd.DataFrame:
        """
        Extract pier definitions for a bridge connection.

        Parameters:
            geom_file: Path to geometry file
            connection_name: Connection name

        Returns:
            pd.DataFrame with columns: PierIndex, Skew, UpstreamStation,
            NumUpstreamPoints, DownstreamStation, NumDownstreamPoints,
            UpstreamWidths, UpstreamElevations, DownstreamWidths, DownstreamElevations

        Raises:
            FileNotFoundError: If geometry file doesn't exist
            ValueError: If connection not found or has no piers
        """
        data = GeomLateral.get_bridge_data(geom_file, connection_name)
        piers = data.get('piers', [])
        if not piers:
            raise ValueError(f"No piers found for connection {connection_name}")

        return pd.DataFrame(piers)

    @staticmethod
    @log_call
    def get_bridge_xs(
        geom_file: Union[str, Path],
        connection_name: str,
        side: int = 1,
    ) -> pd.DataFrame:
        """
        Extract bridge cross-section for a connection.

        Parameters:
            geom_file: Path to geometry file
            connection_name: Connection name
            side: 1 for upstream, 2 for downstream

        Returns:
            pd.DataFrame with columns: Station, Elevation

        Raises:
            FileNotFoundError: If geometry file doesn't exist
            ValueError: If connection or cross-section not found
        """
        data = GeomLateral.get_bridge_data(geom_file, connection_name)
        xs = data['bridge_xs'][side - 1]
        if xs is None or xs['NumPoints'] == 0:
            raise ValueError(f"No bridge XS (side {side}) for connection {connection_name}")

        return pd.DataFrame({'Station': xs['Stations'], 'Elevation': xs['Elevations']})

    @staticmethod
    @log_call
    def get_bridge_approach_xs(
        geom_file: Union[str, Path],
        connection_name: str,
        side: int = 1,
    ) -> pd.DataFrame:
        """
        Extract approach cross-section for a bridge connection.

        Parameters:
            geom_file: Path to geometry file
            connection_name: Connection name
            side: 1 for upstream, 2 for downstream

        Returns:
            pd.DataFrame with columns: Station, Elevation

        Raises:
            FileNotFoundError: If geometry file doesn't exist
            ValueError: If connection or approach XS not found
        """
        data = GeomLateral.get_bridge_data(geom_file, connection_name)
        xs = data['approach_xs'][side - 1]
        if xs is None or xs['NumPoints'] == 0:
            raise ValueError(f"No approach XS (side {side}) for connection {connection_name}")

        return pd.DataFrame({'Station': xs['Stations'], 'Elevation': xs['Elevations']})

    # ------------------------------------------------------------------
    # Bridge sub-record editing
    #
    # Each writer replaces the text of its own record only. Everything else in
    # the block, including record types and fields this class does not read,
    # stays as it was read.
    # ------------------------------------------------------------------

    @staticmethod
    def _build_empty_bridge_skeleton() -> List[str]:
        """Generate the minimal empty Conn BR: skeleton."""
        return [
            "Conn BR: Bridge=-1,0,-1,-1,0\n",
            "Conn BR: Deck Dist Width WeirC Skew NumUp NumDn MinLoCord MaxHiCord MaxSubmerge Is_Ogee\n",
            "0,0,0,0, 0, 0, , , 0.98, 0, 0,0,,\n",
            "Conn BR: BR SE=1,0\n",
            "Conn BR: BR Bank Stations=1,,\n",
            "Conn BR: BR Mann=1,0\n",
            "Conn BR: BR SE=2,0\n",
            "Conn BR: BR Bank Stations=2,,\n",
            "Conn BR: BR Mann=2,0\n",
            "Conn BR: BR Coef=-1,0,0,,,0.8,0,,0,\n",
            "Conn BR: XS SE=1,0\n",
            "Conn BR: XS Bank Stations=1,,\n",
            "Conn BR: XS Mann=1,0\n",
            "Conn BR: XS SE=2,0\n",
            "Conn BR: XS Bank Stations=2,,\n",
            "Conn BR: XS Mann=2,0\n",
        ]

    @staticmethod
    def _read_bridge_block(
        geom_file: Path, connection_name: str
    ) -> Tuple[List[str], slice, List[str]]:
        """Return (file lines, block position, block lines) for editing a bridge.

        Bytes that are not UTF-8 are kept as surrogate escapes for the rewrite.
        """
        with open(geom_file, 'r', encoding='utf-8', errors='surrogateescape') as f:
            lines = f.readlines()

        # The readers show such bytes as U+FFFD, so match names in that form.
        shown = [
            line.encode('utf-8', 'surrogateescape').decode('utf-8', 'replace') for line in lines
        ]
        spans = [
            slice(start, end) for start, end, _, header in GeomLateral._iter_connection_blocks(shown)
            if GeomLateral._connection_name_matches(header, connection_name)
        ]
        if not spans:
            raise ValueError(f"Connection not found: {connection_name}")
        if len(spans) > 1:
            raise ValueError(f"Multiple connection blocks named {connection_name}")

        span = spans[0]
        block_lines = lines[span]
        if not block_lines[-1].endswith('\n'):
            block_lines[-1] += '\n'  # _write_bridge_block takes it off again
        bridges = GeomLateral._bridge_record_starts(block_lines, "Bridge=")
        if not bridges:
            raise ValueError(f"No bridge sub-records for connection {connection_name}")
        if len(bridges) > 1:
            raise ValueError(f"Connection {connection_name} has more than one Conn BR: Bridge= record")
        return lines, span, block_lines

    @staticmethod
    def _write_bridge_block(
        geom_file: Path,
        lines: List[str],
        span: slice,
        block_lines: List[str],
        create_backup: bool,
    ) -> Optional[Path]:
        """Put an edited connection block back and write the geometry file."""
        unterminated = not lines[-1].endswith('\n')
        lines[span] = block_lines
        GeomLateral._stamp_connection(lines, span.start)
        if unterminated:
            lines[-1] = lines[-1].rstrip('\n')
        return GeomParser.safe_write_geometry(
            geom_file, lines, create_backup=create_backup, errors='surrogateescape'
        )

    @staticmethod
    def _find_bridge_records(block_lines: List[str], record: str) -> List[Tuple[int, int]]:
        """Return (start, end) of each ``Conn BR: <record>``, with its data lines."""
        ranges = []
        for start in GeomLateral._bridge_record_starts(block_lines, record):
            if record == GeomLateral.BRIDGE_DECK_RECORD:
                _, end = GeomLateral._parse_conn_br_deck(block_lines, start)
            elif record == GeomLateral.BRIDGE_PIER_RECORD:
                _, end = GeomLateral._parse_conn_br_pier(block_lines, start)
            elif " SE=" in record or " Mann=" in record:
                _, _, end = GeomLateral._parse_conn_br_pairs(block_lines, start)
            else:
                _, end = GeomLateral._read_bridge_vectors(block_lines, start + 1, block_lines[start], [])
            ranges.append((start, end))
        return ranges

    @staticmethod
    def _find_bridge_record(block_lines: List[str], record: str) -> Tuple[int, int]:
        """Return (start, end) of a record that a bridge has once.

        When it is missing, both are the line where it belongs in native order.
        """
        found = GeomLateral._find_bridge_records(block_lines, record)
        if len(found) > 1:
            raise ValueError(f"More than one Conn BR: {record} record")
        if found:
            return found[0]
        order = GeomLateral.BRIDGE_RECORD_ORDER
        position = max(
            end for earlier in order[:order.index(record)]
            for _, end in GeomLateral._find_bridge_records(block_lines, earlier)
        )
        return position, position

    @staticmethod
    def _set_bridge_fields(line: str, values: Dict[int, Any]) -> str:
        """Set numeric comma fields by position; None or '' blanks a field.

        A number equal to the one in the file keeps its text. A numeric string is
        written as supplied.
        """
        body, _ = GeomBridge._split_line_ending(line)
        # The deck values are on a line of their own, without a keyword.
        is_header = ''.join(body.split()).startswith("ConnBR:")
        prefix, separator, payload = body.partition('=') if is_header else ('', '', body)
        fields = payload.split(',')
        for index, value in values.items():
            old = fields[index].strip() if index < len(fields) else None
            new = '' if value is None else str(value).strip()
            if new == old:
                continue
            if new:
                number = GeomBridge._parse_optional_float(value)
                if number is None or not math.isfinite(number):
                    raise ValueError(f"Field {index + 1} of {body!r} must be a finite number, got {value!r}")
                # float() also reads forms such as "1_0", which are not geometry text.
                if not isinstance(value, str) or not re.fullmatch(r'[-+.0-9eE]+', new):
                    if number == GeomBridge._parse_optional_float(old):
                        continue
                    new = GeomNetwork._format_number(number)
            GeomBridge._set_comma_field(fields, index, new)
        return f"{prefix}{separator}{','.join(fields)}\n"

    @staticmethod
    def _format_bridge_values(values: Sequence[Any], allow_blank: bool = False) -> List[str]:
        """Format one vector as HEC-RAS does; a missing low chord is a blank field."""
        width, per_line = GeomLateral.FIXED_WIDTH_COLUMN, GeomLateral.VALUES_PER_LINE
        fields = [
            ' ' * width if allow_blank and GeomBridge._is_missing(value)
            else GeomCrossSection._format_native_field(value, width)
            for value in values
        ]
        return [
            ''.join(fields[i:i + per_line]) + '\n' for i in range(0, len(fields), per_line)
        ]

    @staticmethod
    def _set_bridge_section(
        geom_file: Path,
        connection_name: str,
        prefix: str,
        sta_elev_df: pd.DataFrame,
        side: int,
        bank_stations: Optional[Tuple[float, float]],
        mannings_n: Optional[List[Tuple[float, float]]],
        create_backup: bool,
    ) -> Optional[Path]:
        """Write the supplied parts of a bridge (BR) or approach (XS) section."""
        if side not in (1, 2):
            raise ValueError(f"side must be 1 (upstream) or 2 (downstream), got {side!r}")
        side = int(side)

        lines, span, block_lines = GeomLateral._read_bridge_block(geom_file, connection_name)
        start, end = GeomLateral._find_bridge_record(block_lines, f"{prefix} SE={side},")
        is_new = start == end

        def put(table, empty, supplied, values, pairs=()):
            if not supplied and not is_new:
                return
            record = f"{prefix} {table}={side},"
            start, end = GeomLateral._find_bridge_record(block_lines, record)
            # A new section also gets the empty records HEC-RAS writes with it.
            if not supplied and end > start:
                return
            header = block_lines[start] if end > start else f"Conn BR: {record}{empty}\n"
            block_lines[start:end] = [
                GeomLateral._set_bridge_fields(header, values),
                *GeomLateral._format_bridge_values([value for pair in pairs for value in pair]),
            ]

        points = list(zip(sta_elev_df['Station'].tolist(), sta_elev_df['Elevation'].tolist()))
        put("SE", "0", True, {1: len(points)}, points)
        banks = {}
        if bank_stations:
            banks[1], banks[2] = bank_stations
        put("Bank Stations", ",", bool(bank_stations), banks)
        try:
            n_values = [(station, n) for station, n in mannings_n] if mannings_n is not None else []
        except TypeError as e:
            raise ValueError(f"Manning's n points must be (station, n) pairs: {e}") from e
        put("Mann", "0", mannings_n is not None, {1: len(n_values)}, n_values)

        return GeomLateral._write_bridge_block(geom_file, lines, span, block_lines, create_backup)

    @staticmethod
    def _match_existing_piers(
        piers: List[Dict[str, Any]], existing: List[Dict[str, Any]]
    ) -> List[Optional[int]]:
        """Return the index of the existing pier each supplied pier edits, or None if new.

        Each existing pier is used once. Ambiguous input raises ValueError.
        """
        def stations(pier):
            return tuple(
                GeomBridge._parse_optional_float(pier.get(key))
                for key in ('UpstreamStation', 'DownstreamStation')
            )

        matches: List[Optional[int]] = [None] * len(piers)
        old_stations = [stations(pier) for pier in existing]
        numbers = {}
        for i, pier in enumerate(piers):
            if GeomBridge._is_missing(pier.get('PierIndex')):
                continue
            number = GeomLateral._whole_number(pier['PierIndex'], "PierIndex", 1)
            if number in numbers.values():
                raise ValueError(f"PierIndex {number} is supplied more than once")
            numbers[i] = number
            if number <= len(existing):
                matches[i] = number - 1
            elif stations(pier) in old_stations:
                raise ValueError(
                    f"PierIndex {number} is not in the file, but a pier at its stations is. "
                    "Read the piers again, or omit PierIndex"
                )

        unnumbered = [i for i in range(len(piers)) if i not in numbers]
        new_stations = [stations(pier) for pier in piers]
        for i in unnumbered:
            key = new_stations[i]
            if key == (None, None):
                continue
            found = [k for k, old in enumerate(old_stations) if old == key and k not in matches]
            if len(found) > 1 or new_stations.count(key) > 1:
                raise ValueError(f"More than one pier at stations {key}; supply PierIndex")
            if found:
                matches[i] = found[0]
        if len(piers) == len(existing):
            for i in unnumbered:
                if matches[i] is None and i not in matches:
                    matches[i] = i

        # Omitted stations come from the matched pier, so check the final pairs too.
        final_stations = []
        for new, match in zip(new_stations, matches):
            old = old_stations[match] if match is not None else (None, None)
            final_stations.append(tuple(o if n is None else n for n, o in zip(new, old)))
        for i in unnumbered:
            if final_stations.count(final_stations[i]) > 1:
                raise ValueError(
                    f"More than one pier at stations {final_stations[i]}; supply PierIndex"
                )
        return matches

    # ------------------------------------------------------------------
    # Bridge connection public write methods
    # ------------------------------------------------------------------

    @staticmethod
    @log_call
    def set_bridge_deck(
        geom_file: Union[str, Path],
        connection_name: str,
        deck_df: pd.DataFrame,
        *,
        deck_distance: Optional[float] = None,
        weir_coef: Optional[float] = None,
        create_backup: bool = True,
    ) -> Optional[Path]:
        """
        Write deck geometry for a bridge connection.

        Only the deck record changes. Its other fields (width, skew, low and
        high chord limits, submergence, ogee flag and the last four fields)
        keep the text already in the file.

        Parameters:
            geom_file: Path to geometry file
            connection_name: Connection name
            deck_df: DataFrame with columns Location, Station, Elevation, LowChord.
                A missing LowChord (NaN or None) is written as a blank field.
            deck_distance: Distance between upstream and downstream faces. When
                omitted, an existing deck keeps its value; a deck record without
                points keeps a nonzero value, else gets 50.0.
            weir_coef: Weir discharge coefficient for deck overflow. Omitted as
                for deck_distance, with a default of 2.6.
            create_backup: Create .bak backup before writing (default True)

        Returns:
            Optional[Path]: Backup path when create_backup=True, else None
        """
        geom_file = Path(geom_file)
        if not geom_file.exists():
            raise FileNotFoundError(f"Geometry file not found: {geom_file}")

        try:
            lines, span, block_lines = GeomLateral._read_bridge_block(geom_file, connection_name)
            locations = ('upstream', 'downstream')
            if not deck_df['Location'].isin(locations).all():
                raise ValueError("Location must be 'upstream' or 'downstream' in every row")
            faces = [deck_df[deck_df['Location'] == location] for location in locations]

            start, end = GeomLateral._find_bridge_record(block_lines, GeomLateral.BRIDGE_DECK_RECORD)
            source = block_lines[start:end] or GeomLateral._build_empty_bridge_skeleton()[1:3]
            header, params = source[:2]
            has_points = len(source) > 2

            values = {4: len(faces[0]), 5: len(faces[1])}
            fields = [part.strip() for part in params.split(',')]
            for index, value, default in ((0, deck_distance, 50.0), (2, weir_coef, 2.6)):
                if value is None and not has_points and not GeomBridge._parse_optional_float(fields[index]):
                    value = default
                if value is not None:
                    values[index] = value

            new_lines = [header, GeomLateral._set_bridge_fields(params, values)]
            for face in faces:
                for column in ('Station', 'Elevation', 'LowChord'):
                    new_lines.extend(GeomLateral._format_bridge_values(
                        face[column].tolist(), allow_blank=column == 'LowChord'
                    ))
            block_lines[start:end] = new_lines
            return GeomLateral._write_bridge_block(geom_file, lines, span, block_lines, create_backup)

        except FileNotFoundError:
            raise
        except ValueError:
            raise
        except Exception as e:
            logger.error(f"Error writing bridge deck: {str(e)}")
            raise IOError(f"Failed to write bridge deck: {str(e)}")

    @staticmethod
    @log_call
    def set_bridge_piers(
        geom_file: Union[str, Path],
        connection_name: str,
        piers,
        *,
        create_backup: bool = True,
    ) -> Optional[Path]:
        """
        Write pier definitions for a bridge connection.

        The supplied piers replace the existing ones; no other record changes.
        A pier edits the existing pier with its ``PierIndex``, as
        ``get_bridge_piers`` numbers the current file. Without a ``PierIndex``
        it edits the pier at the same stations, else the pier at the same
        position when the number of piers is unchanged. Each existing pier is
        edited once; any other pier is new and needs both stations. An edited
        pier keeps the header fields after the point counts, and the value of
        every key it omits. A missing value (NaN or None) counts as omitted,
        because pandas fills absent cells that way; pass ``[]`` to clear a width
        or elevation list and ``''`` to blank the skew. Point counts come from
        the width and elevation lists. An empty list or DataFrame removes all
        piers.

        Parameters:
            geom_file: Path to geometry file
            connection_name: Connection name
            piers (pandas.DataFrame or list[dict]): DataFrame or list of dicts with pier data
            create_backup: Create .bak backup before writing (default True)

        Returns:
            Optional[Path]: Backup path when create_backup=True, else None

        Raises:
            ValueError: If a pier is incomplete or not numeric, if it is unclear
                which existing pier it edits, or if piers are added, removed or
                reordered while other records stand between the existing piers
        """
        geom_file = Path(geom_file)
        if not geom_file.exists():
            raise FileNotFoundError(f"Geometry file not found: {geom_file}")

        try:
            records = piers.to_dict('records') if isinstance(piers, pd.DataFrame) else list(piers)
            pier_list = [
                {
                    key: value for key, value in pier.items()
                    if not (pd.api.types.is_scalar(value) and GeomBridge._is_missing(value))
                }
                for pier in records
            ]

            lines, span, block_lines = GeomLateral._read_bridge_block(geom_file, connection_name)
            record = GeomLateral.BRIDGE_PIER_RECORD
            ranges = GeomLateral._find_bridge_records(block_lines, record)
            existing = [GeomLateral._parse_conn_br_pier(block_lines, start)[0] for start, _ in ranges]

            if not all(pier_list):
                raise ValueError("A pier record is empty; pass an empty list to remove all piers")
            matches = GeomLateral._match_existing_piers(pier_list, existing)
            keys = GeomLateral.BRIDGE_PIER_VECTORS
            new_blocks = []
            for match, pier in zip(matches, pier_list):
                for key in ('UpstreamStation', 'DownstreamStation'):
                    if (match is None or key in pier) and not str(pier.get(key, '')).strip():
                        raise ValueError(f"{key} is required")
                old = existing[match] if match is not None else {key: [] for key in keys}
                old_lines = block_lines[slice(*ranges[match])] if match is not None else []
                vectors = [pier.get(key, old[key]) for key in keys]
                vectors = [list(v) if pd.api.types.is_list_like(v) else [v] for v in vectors]
                for i in (0, 2):
                    if len(vectors[i]) != len(vectors[i + 1]):
                        raise ValueError(f"{keys[i]} and {keys[i + 1]} must have the same length")
                fields = {0: 'Skew', 1: 'UpstreamStation', 3: 'DownstreamStation'}
                header = GeomLateral._set_bridge_fields(
                    old_lines[0] if old_lines else f"Conn BR: {record}  ,, 0 ,, 0 , 0 , 0 , 0 ,,\n",
                    {
                        **{index: pier[key] for index, key in fields.items() if key in pier},
                        2: len(vectors[0]), 4: len(vectors[2]),
                    },
                )
                rows = old_lines[1:]
                if vectors != [old[key] for key in keys]:
                    rows = [line for v in vectors for line in GeomLateral._format_bridge_values(v)]
                new_blocks.append([header, *rows])

            if matches == list(range(len(ranges))):
                for (start, end), new_lines in reversed(list(zip(ranges, new_blocks))):
                    block_lines[start:end] = new_lines
            elif any(end != start for (_, end), (start, _) in zip(ranges, ranges[1:])):
                raise ValueError(
                    "Other lines stand between the piers, so piers cannot be added, "
                    "removed or reordered"
                )
            else:
                start = ranges[0][0] if ranges else GeomLateral._find_bridge_record(block_lines, record)[0]
                end = ranges[-1][1] if ranges else start
                block_lines[start:end] = [line for new_lines in new_blocks for line in new_lines]
            return GeomLateral._write_bridge_block(geom_file, lines, span, block_lines, create_backup)

        except FileNotFoundError:
            raise
        except ValueError:
            raise
        except Exception as e:
            logger.error(f"Error writing bridge piers: {str(e)}")
            raise IOError(f"Failed to write bridge piers: {str(e)}")

    @staticmethod
    @log_call
    def set_bridge_xs(
        geom_file: Union[str, Path],
        connection_name: str,
        sta_elev_df: pd.DataFrame,
        side: int = 1,
        *,
        bank_stations: Optional[Tuple[float, float]] = None,
        mannings_n: Optional[List[Tuple[float, float]]] = None,
        create_backup: bool = True,
    ) -> Optional[Path]:
        """
        Write bridge cross-section for a connection.

        Parameters:
            geom_file: Path to geometry file
            connection_name: Connection name
            sta_elev_df: DataFrame with Station and Elevation columns
            side: 1 for upstream, 2 for downstream
            bank_stations: (left, right) bank station tuple; omitted, the existing record is kept
            mannings_n: List of (station, n_value) tuples; omitted, the existing record is kept
            create_backup: Create .bak backup before writing (default True)

        Returns:
            Optional[Path]: Backup path when create_backup=True, else None
        """
        geom_file = Path(geom_file)
        if not geom_file.exists():
            raise FileNotFoundError(f"Geometry file not found: {geom_file}")

        try:
            return GeomLateral._set_bridge_section(
                geom_file, connection_name, "BR", sta_elev_df, side,
                bank_stations, mannings_n, create_backup,
            )

        except FileNotFoundError:
            raise
        except ValueError:
            raise
        except Exception as e:
            logger.error(f"Error writing bridge XS: {str(e)}")
            raise IOError(f"Failed to write bridge XS: {str(e)}")

    @staticmethod
    @log_call
    def set_bridge_approach_xs(
        geom_file: Union[str, Path],
        connection_name: str,
        sta_elev_df: pd.DataFrame,
        side: int = 1,
        *,
        bank_stations: Optional[Tuple[float, float]] = None,
        mannings_n: Optional[List[Tuple[float, float]]] = None,
        create_backup: bool = True,
    ) -> Optional[Path]:
        """
        Write approach cross-section for a bridge connection.

        Parameters:
            geom_file: Path to geometry file
            connection_name: Connection name
            sta_elev_df: DataFrame with Station and Elevation columns
            side: 1 for upstream, 2 for downstream
            bank_stations: (left, right) bank station tuple; omitted, the existing record is kept
            mannings_n: List of (station, n_value) tuples; omitted, the existing record is kept
            create_backup: Create .bak backup before writing (default True)

        Returns:
            Optional[Path]: Backup path when create_backup=True, else None
        """
        geom_file = Path(geom_file)
        if not geom_file.exists():
            raise FileNotFoundError(f"Geometry file not found: {geom_file}")

        try:
            return GeomLateral._set_bridge_section(
                geom_file, connection_name, "XS", sta_elev_df, side,
                bank_stations, mannings_n, create_backup,
            )

        except FileNotFoundError:
            raise
        except ValueError:
            raise
        except Exception as e:
            logger.error(f"Error writing bridge approach XS: {str(e)}")
            raise IOError(f"Failed to write bridge approach XS: {str(e)}")

    @staticmethod
    @log_call
    def set_bridge_coefficients(
        geom_file: Union[str, Path],
        connection_name: str,
        coefficients: List[str],
        *,
        create_backup: bool = True,
    ) -> Optional[Path]:
        """
        Write bridge hydraulic coefficients for a connection.

        Parameters:
            geom_file: Path to geometry file
            connection_name: Connection name
            coefficients: List of coefficient strings matching Conn BR: BR Coef= format.
                A numeric string is written as supplied; None or '' blanks a field.
                Fields after the end of a shorter list keep their values.
            create_backup: Create .bak backup before writing (default True)

        Returns:
            Optional[Path]: Backup path when create_backup=True, else None
        """
        geom_file = Path(geom_file)
        if not geom_file.exists():
            raise FileNotFoundError(f"Geometry file not found: {geom_file}")

        try:
            lines, span, block_lines = GeomLateral._read_bridge_block(geom_file, connection_name)
            record = "BR Coef="
            start, end = GeomLateral._find_bridge_record(block_lines, record)
            header = block_lines[start] if end > start else f"Conn BR: {record}\n"
            block_lines[start:end] = [
                GeomLateral._set_bridge_fields(header, dict(enumerate(coefficients)))
            ]
            return GeomLateral._write_bridge_block(geom_file, lines, span, block_lines, create_backup)

        except FileNotFoundError:
            raise
        except ValueError:
            raise
        except Exception as e:
            logger.error(f"Error writing bridge coefficients: {str(e)}")
            raise IOError(f"Failed to write bridge coefficients: {str(e)}")
