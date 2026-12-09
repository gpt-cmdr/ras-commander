"""
GeomPump - Pump station operations for HEC-RAS plain-text geometry files (.g##).

This module provides static methods for reading, adding, and removing
``Pump Station=`` blocks in HEC-RAS plain-text geometry files, including
standalone 2D-to-2D and 1D-cross-section-to-2D pump stations with stored
16-character fixed-width GIS centerlines (``Pump Station Group Pump Centerline=``)
and 8-character fixed-width head-discharge curves (``Pump Station Group HQ=``).

All methods are static and designed to be used without instantiation.
"""

import math
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple, Union

import pandas as pd

from .._ras_text import _split_ras_records, _write_ras_text
from ..Decorators import log_call
from ..LoggingConfig import get_logger
from .GeomParser import GeomParser

logger = get_logger(__name__)

_PUMP_STATION_COLUMNS = [
    "Name",
    "X",
    "Y",
    "FromRiver",
    "FromReach",
    "FromRS",
    "FromArea",
    "FromPipeNode",
    "ToRiver",
    "ToReach",
    "ToRS",
    "ToArea",
    "ToPipeNode",
    "ReferenceRiver",
    "ReferenceReach",
    "ReferenceRS",
    "ReferenceArea",
    "ReferencePipeNode",
    "TWMin",
    "NumGroups",
    "NumPumps",
    "Groups",
]

_INSERT_BEFORE_PREFIXES = (
    "LCMann Time=",
    "LCMann Region Time=",
    "LCMann Table=",
    "Chan Stop Cuts=",
    "Use User Specified Reach Order=",
)


def _parse_optional_float(raw: str) -> Optional[float]:
    text = raw.strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def _format_number(value: Optional[float]) -> str:
    if value is None:
        return ""
    num = float(value)
    if not math.isfinite(num):
        raise ValueError(f"Expected finite numeric value, got {value!r}")
    if num == 0.0:
        num = 0.0
    if num.is_integer():
        return str(int(num))
    return f"{num:.15g}"


def _validate_fixed_text(value: str, field: str, max_len: int) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field} must be a string, got {type(value).__name__}")
    cleaned = value.strip()
    if not cleaned:
        raise ValueError(f"{field} must be non-empty")
    if len(cleaned) > max_len:
        raise ValueError(
            f"{field} {cleaned!r} exceeds HEC-RAS {max_len}-character limit"
        )
    if any(ch in cleaned for ch in (",", "\r", "\n")):
        raise ValueError(f"{field} {cleaned!r} cannot contain commas or newlines")
    return cleaned


def _parse_count_header(value_str: str, keyword: str) -> int:
    token = value_str.strip().split(",")[0].strip()
    try:
        count = int(token)
    except ValueError as exc:
        raise ValueError(f"Invalid count for {keyword}: {value_str!r}") from exc
    if count < 0:
        raise ValueError(f"Negative count for {keyword}: {count}")
    return count


def _parse_endpoint_fields(payload: str) -> Dict[str, Any]:
    parts = payload.split(",")
    while len(parts) < 6:
        parts.append("")
    return {
        "river": parts[0].strip(),
        "reach": parts[1].strip(),
        "rs": parts[2].strip(),
        "area": parts[3].strip(),
        "flag": parts[4].strip(),
        "pipe_node": parts[5].strip(),
    }


def _format_endpoint_line(
    prefix: str,
    location: Optional[Mapping[str, Any]],
    *,
    require_target: bool,
) -> str:
    if location is None:
        return f"{prefix}{' ' * 16},{' ' * 16},{' ' * 8},{' ' * 16},"

    river = str(location.get("river", "") or "").strip()
    reach = str(location.get("reach", "") or "").strip()
    rs = str(location.get("rs", "") or "").strip()
    area = str(location.get("area", "") or "").strip()
    pipe_node = str(location.get("pipe_node", "") or "").strip()
    flag_raw = location.get("flag", "")
    flag = "" if flag_raw is None else str(flag_raw).strip()

    has_1d = any((river, reach, rs))
    if has_1d and not all((river, reach, rs)):
        raise ValueError(
            f"{prefix} 1D endpoint requires river, reach, and rs together; got {dict(location)!r}"
        )
    if has_1d and (area or pipe_node):
        raise ValueError(
            f"{prefix} cannot mix 1D river/reach/rs with area or pipe_node: {dict(location)!r}"
        )
    if area and pipe_node:
        raise ValueError(
            f"{prefix} cannot specify both area and pipe_node: {dict(location)!r}"
        )
    if require_target and not (has_1d or area or pipe_node):
        raise ValueError(
            f"{prefix} requires either (river, reach, rs), area, or pipe_node"
        )

    if river:
        river = _validate_fixed_text(river, f"{prefix} river", 16)
    if reach:
        reach = _validate_fixed_text(reach, f"{prefix} reach", 16)
    if rs:
        rs = _validate_fixed_text(rs, f"{prefix} rs", 8)
    if area:
        area = _validate_fixed_text(area, f"{prefix} area", 16)
    if pipe_node:
        pipe_node = _validate_fixed_text(pipe_node, f"{prefix} pipe_node", 32)
    if any(ch in flag for ch in (",", "\r", "\n")):
        raise ValueError(f"{prefix} flag cannot contain commas or newlines")

    if has_1d and flag == "":
        flag = "0"

    base = f"{prefix}{river:<16},{reach:<16},{rs:<8},{area:<16},{flag}"
    if pipe_node:
        return f"{base},{pipe_node:<32}"
    return base


class GeomPump:
    """
    Operations for reading and authoring pump stations in HEC-RAS geometry files.

    All methods are static and designed to be used without instantiation.
    """

    @staticmethod
    def _scan_station_spans(records: Sequence[str]) -> List[Tuple[str, int, int]]:
        """Return ``(station_name, start_idx, end_idx)`` for every Pump Station block.

        ``end_idx`` is exclusive and includes one immediately following blank
        separator line when present.
        """
        spans: List[Tuple[str, int, int]] = []
        i = 0
        n = len(records)
        while i < n:
            stripped = records[i].rstrip("\r\n")
            if not stripped.startswith("Pump Station="):
                i += 1
                continue

            start = i
            station_name = stripped[len("Pump Station=") :].split(",")[0].strip()
            i += 1
            while i < n:
                line = records[i].rstrip("\r\n")
                if line.startswith("Pump Station="):
                    break
                if line.startswith("Pump Station Group Pump Centerline="):
                    count = _parse_count_header(
                        line[len("Pump Station Group Pump Centerline=") :],
                        "Pump Station Group Pump Centerline=",
                    )
                    i += 1 + math.ceil(count / 2)
                    continue
                if line.startswith("Pump Station Group HQ="):
                    count = _parse_count_header(
                        line[len("Pump Station Group HQ=") :],
                        "Pump Station Group HQ=",
                    )
                    i += 1 + math.ceil(count / 5)
                    continue
                if line.startswith("Pump Station "):
                    i += 1
                    continue
                break

            if i < n and records[i].rstrip("\r\n") == "":
                i += 1
            spans.append((station_name, start, i))
        return spans

    @staticmethod
    def _parse_station_block(records: Sequence[str]) -> Dict[str, Any]:
        header = records[0].rstrip("\r\n")[len("Pump Station=") :]
        header_parts = header.split(",")
        name = header_parts[0].strip()
        x_val = _parse_optional_float(header_parts[1]) if len(header_parts) > 1 else None
        y_val = _parse_optional_float(header_parts[2]) if len(header_parts) > 2 else None

        from_ep = _parse_endpoint_fields("")
        to_ep = _parse_endpoint_fields("")
        ref_ep = _parse_endpoint_fields("")
        tw_min: Optional[float] = None
        groups: List[Dict[str, Any]] = []
        current_group: Optional[Dict[str, Any]] = None
        current_pump: Optional[Dict[str, Any]] = None

        i = 1
        n = len(records)
        while i < n:
            line = records[i].rstrip("\r\n")
            if not line:
                i += 1
                continue
            if line.startswith("Pump Station From="):
                from_ep = _parse_endpoint_fields(line[len("Pump Station From=") :])
                i += 1
            elif line.startswith("Pump Station To="):
                to_ep = _parse_endpoint_fields(line[len("Pump Station To=") :])
                i += 1
            elif line.startswith("Pump Station Reference="):
                ref_ep = _parse_endpoint_fields(line[len("Pump Station Reference=") :])
                i += 1
            elif line.startswith("Pump Station TW Min="):
                tw_min = _parse_optional_float(line[len("Pump Station TW Min=") :])
                i += 1
            elif line.startswith("Pump Station Group="):
                parts = line[len("Pump Station Group=") :].split(",")
                current_group = {
                    "name": parts[0].strip() if parts else "",
                    "use_advanced": (
                        parts[1].strip().lower() == "true" if len(parts) > 1 else False
                    ),
                    "inlet_width": (
                        _parse_optional_float(parts[2]) if len(parts) > 2 else None
                    ),
                    "outlet_width": (
                        _parse_optional_float(parts[3]) if len(parts) > 3 else None
                    ),
                    "width": (
                        _parse_optional_float(parts[4]) if len(parts) > 4 else None
                    ),
                    "pumps": [],
                    "hq_curve": [],
                }
                groups.append(current_group)
                current_pump = None
                i += 1
            elif line.startswith("Pump Station Group Pump="):
                parts = line[len("Pump Station Group Pump=") :].split(",")
                current_pump = {
                    "name": parts[0].strip() if parts else "",
                    "on_elev": (
                        _parse_optional_float(parts[1]) if len(parts) > 1 else None
                    ),
                    "off_elev": (
                        _parse_optional_float(parts[2]) if len(parts) > 2 else None
                    ),
                    "centerline": [],
                }
                if current_group is not None:
                    current_group["pumps"].append(current_pump)
                i += 1
            elif line.startswith("Pump Station Group Pump Centerline="):
                count = _parse_count_header(
                    line[len("Pump Station Group Pump Centerline=") :],
                    "Pump Station Group Pump Centerline=",
                )
                n_lines = math.ceil(count / 2)
                raw_vals: List[float] = []
                for data_line in records[i + 1 : i + 1 + n_lines]:
                    raw_vals.extend(
                        GeomParser.parse_fixed_width(data_line, column_width=16)
                    )
                if len(raw_vals) < count * 2:
                    raise ValueError(
                        f"Pump station {name!r}: expected {count} centerline pairs, "
                        f"parsed {len(raw_vals) // 2}"
                    )
                coords = [
                    (raw_vals[2 * idx], raw_vals[2 * idx + 1]) for idx in range(count)
                ]
                if current_pump is not None:
                    current_pump["centerline"] = coords
                i += 1 + n_lines
            elif line.startswith("Pump Station Group HQ="):
                count = _parse_count_header(
                    line[len("Pump Station Group HQ=") :],
                    "Pump Station Group HQ=",
                )
                n_lines = math.ceil(count / 5)
                raw_vals = []
                for data_line in records[i + 1 : i + 1 + n_lines]:
                    raw_vals.extend(
                        GeomParser.parse_fixed_width(data_line, column_width=8)
                    )
                if len(raw_vals) < count * 2:
                    raise ValueError(
                        f"Pump station {name!r}: expected {count} HQ pairs, "
                        f"parsed {len(raw_vals) // 2}"
                    )
                hq = [
                    (raw_vals[2 * idx], raw_vals[2 * idx + 1]) for idx in range(count)
                ]
                if current_group is not None:
                    current_group["hq_curve"] = hq
                i += 1 + n_lines
            else:
                i += 1

        return {
            "Name": name,
            "X": x_val,
            "Y": y_val,
            "FromRiver": from_ep["river"],
            "FromReach": from_ep["reach"],
            "FromRS": from_ep["rs"],
            "FromArea": from_ep["area"],
            "FromPipeNode": from_ep["pipe_node"],
            "ToRiver": to_ep["river"],
            "ToReach": to_ep["reach"],
            "ToRS": to_ep["rs"],
            "ToArea": to_ep["area"],
            "ToPipeNode": to_ep["pipe_node"],
            "ReferenceRiver": ref_ep["river"],
            "ReferenceReach": ref_ep["reach"],
            "ReferenceRS": ref_ep["rs"],
            "ReferenceArea": ref_ep["area"],
            "ReferencePipeNode": ref_ep["pipe_node"],
            "TWMin": tw_min,
            "NumGroups": len(groups),
            "NumPumps": sum(len(g["pumps"]) for g in groups),
            "Groups": groups,
        }

    @staticmethod
    def _format_station_block(
        name: str,
        from_location: Mapping[str, Any],
        to_location: Mapping[str, Any],
        groups: Sequence[Mapping[str, Any]],
        *,
        xy: Optional[Tuple[float, float]] = None,
        label_xy: Optional[Tuple[float, float]] = None,
        reference: Optional[Mapping[str, Any]] = None,
        tw_min: Optional[float] = None,
        newline: str = "\r\n",
    ) -> List[str]:
        station_name = _validate_fixed_text(name, "Pump station name", 16)
        if not groups:
            raise ValueError("groups must contain at least one pump group")

        from_line = _format_endpoint_line(
            "Pump Station From=", from_location, require_target=True
        )
        to_line = _format_endpoint_line(
            "Pump Station To=", to_location, require_target=True
        )
        ref_line = _format_endpoint_line(
            "Pump Station Reference=", reference, require_target=False
        )

        # Resolve station XY: explicit xy, else first centerline point if present.
        resolved_xy = xy
        if resolved_xy is None:
            for grp in groups:
                for pump in grp.get("pumps", ()):
                    cl = pump.get("centerline")
                    if cl:
                        resolved_xy = (float(cl[0][0]), float(cl[0][1]))
                        break
                if resolved_xy is not None:
                    break

        if resolved_xy is not None:
            if len(resolved_xy) != 2:
                raise ValueError(f"xy must be a (x, y) pair, got {resolved_xy!r}")
            sx = _format_number(resolved_xy[0])
            sy = _format_number(resolved_xy[1])
        else:
            sx, sy = "", ""

        if label_xy is not None:
            if len(label_xy) != 2:
                raise ValueError(
                    f"label_xy must be a (x, y) pair, got {label_xy!r}"
                )
            lx = _format_number(label_xy[0])
            ly = _format_number(label_xy[1])
        else:
            lx, ly = "", ""

        lines: List[str] = [
            f"Pump Station={station_name:<16},{sx},{sy},,,{lx},{ly}",
            from_line,
            to_line,
            ref_line,
        ]
        if tw_min is not None:
            lines.append(f"Pump Station TW Min={_format_number(tw_min)}")

        for group in groups:
            gname = _validate_fixed_text(
                group.get("name", ""), "Pump group name", 16
            )
            use_advanced = "True" if bool(group.get("use_advanced", False)) else "False"
            inlet_width_raw = group.get("inlet_width")
            if inlet_width_raw is not None:
                inlet_val = float(inlet_width_raw)
                if not math.isfinite(inlet_val) or inlet_val <= 0:
                    raise ValueError(
                        f"Pump group {gname!r} inlet_width must be finite and positive, got {inlet_width_raw!r}"
                    )
            outlet_width_raw = group.get("outlet_width")
            if outlet_width_raw is not None:
                outlet_val = float(outlet_width_raw)
                if not math.isfinite(outlet_val) or outlet_val <= 0:
                    raise ValueError(
                        f"Pump group {gname!r} outlet_width must be finite and positive, got {outlet_width_raw!r}"
                    )
            inlet_w = _format_number(inlet_width_raw)
            outlet_w = _format_number(outlet_width_raw)
            width = group.get("width")
            if width is not None:
                width_val = float(width)
                if not math.isfinite(width_val) or width_val <= 0:
                    raise ValueError(
                        f"Pump group {gname!r} width must be finite and positive, got {width!r}"
                    )
                lines.append(
                    f"Pump Station Group={gname:<16},{use_advanced},{inlet_w},{outlet_w},{_format_number(width_val)}"
                )
            else:
                lines.append(
                    f"Pump Station Group={gname:<16},{use_advanced},{inlet_w},{outlet_w}"
                )

            pumps = group.get("pumps")
            if not pumps:
                raise ValueError(
                    f"Pump group {gname!r} must contain at least one pump"
                )
            for pump in pumps:
                pname = _validate_fixed_text(
                    pump.get("name", ""), "Pump name", 16
                )
                if "on_elev" not in pump or "off_elev" not in pump:
                    raise ValueError(
                        f"Pump {pname!r} requires 'on_elev' and 'off_elev'"
                    )
                on_str = _format_number(pump["on_elev"])
                off_str = _format_number(pump["off_elev"])
                lines.append(f"Pump Station Group Pump={pname:<16},{on_str},{off_str}")

                centerline = pump.get("centerline")
                if centerline is not None:
                    pts = list(centerline)
                    if len(pts) < 2:
                        raise ValueError(
                            f"Pump {pname!r} centerline requires at least 2 (x, y) pairs"
                        )
                    flat_xy: List[float] = []
                    for pt in pts:
                        if len(pt) != 2:
                            raise ValueError(
                                f"Pump {pname!r} centerline point must be (x, y), got {pt!r}"
                            )
                        x_pt, y_pt = float(pt[0]), float(pt[1])
                        if not (math.isfinite(x_pt) and math.isfinite(y_pt)):
                            raise ValueError(
                                f"Pump {pname!r} centerline contains non-finite coordinate: {pt!r}"
                            )
                        flat_xy.extend((x_pt, y_pt))
                    lines.append(f"Pump Station Group Pump Centerline= {len(pts)} ")
                    for formatted in GeomParser.format_fixed_width(
                        flat_xy,
                        column_width=16,
                        values_per_line=4,
                        precision=8,
                    ):
                        lines.append(formatted.rstrip("\r\n"))

            hq_curve = group.get("hq_curve")
            if not hq_curve or len(hq_curve) < 2:
                raise ValueError(
                    f"Pump group {gname!r} hq_curve requires at least 2 (head, flow) pairs"
                )
            flat_hq: List[float] = []
            for pair in hq_curve:
                if len(pair) != 2:
                    raise ValueError(
                        f"Pump group {gname!r} HQ pair must be (head, flow), got {pair!r}"
                    )
                head, flow = float(pair[0]), float(pair[1])
                if not (math.isfinite(head) and math.isfinite(flow)):
                    raise ValueError(
                        f"Pump group {gname!r} HQ curve contains non-finite value: {pair!r}"
                    )
                flat_hq.extend((head, flow))
            lines.append(f"Pump Station Group HQ= {len(hq_curve)} ")
            for formatted in GeomParser.format_fixed_width(
                flat_hq,
                column_width=8,
                values_per_line=10,
                precision=2,
            ):
                lines.append(formatted.rstrip("\r\n"))

        lines.append("")
        return [f"{line}{newline}" for line in lines]

    @staticmethod
    def _find_insert_index(
        records: Sequence[str], spans: Sequence[Tuple[str, int, int]]
    ) -> int:
        if spans:
            return spans[-1][2]
        for idx, rec in enumerate(records):
            stripped = rec.rstrip("\r\n")
            if any(stripped.startswith(prefix) for prefix in _INSERT_BEFORE_PREFIXES):
                return idx
        return len(records)

    @staticmethod
    @log_call
    def get_pump_stations(geom_file: Union[str, Path]) -> pd.DataFrame:
        """
        Read all ``Pump Station=`` blocks from a plain-text HEC-RAS geometry file.

        Args:
            geom_file: Path to the plain-text HEC-RAS geometry file (``.g##``).

        Returns:
            pd.DataFrame: One row per pump station with endpoint metadata,
            group/pump counts, and parsed ``Groups`` (including 16-character
            fixed-width ``centerline`` coordinates and 8-character ``hq_curve``
            pairs). Returns an empty DataFrame with the canonical columns when
            no pump stations exist.

        Raises:
            FileNotFoundError: If ``geom_file`` does not exist.
            ValueError: If a pump station block has malformed count or table data.
        """
        path = Path(geom_file)
        if not path.exists():
            raise FileNotFoundError(f"Geometry file not found: {path}")

        text = path.read_bytes().decode("latin-1")
        records = _split_ras_records(text, keepends=True)
        spans = GeomPump._scan_station_spans(records)
        if not spans:
            return pd.DataFrame(columns=_PUMP_STATION_COLUMNS)

        rows = [
            GeomPump._parse_station_block(records[start:end])
            for _, start, end in spans
        ]
        return pd.DataFrame(rows, columns=_PUMP_STATION_COLUMNS)

    @staticmethod
    @log_call
    def add_pump_station(
        geom_file: Union[str, Path],
        name: str,
        from_location: Mapping[str, Any],
        to_location: Mapping[str, Any],
        groups: Sequence[Mapping[str, Any]],
        *,
        xy: Optional[Tuple[float, float]] = None,
        label_xy: Optional[Tuple[float, float]] = None,
        reference: Optional[Mapping[str, Any]] = None,
        tw_min: Optional[float] = None,
        create_backup: bool = True,
    ) -> Optional[Path]:
        """
        Insert a ``Pump Station=`` block into a plain-text HEC-RAS geometry file.

        Supports standalone 2D-to-2D (``area`` on both ends), 1D-XS-to-2D
        (``river``/``reach``/``rs`` on one end and ``area`` on the other),
        1D-to-1D, and pipe-node endpoints. Per-pump GIS centerlines are written
        in HEC-RAS's 16-character fixed-width XY format (2 pairs per line) and
        head-discharge curves in the 8-character fixed-width format (5 pairs per
        line).

        This writes plain-text geometry records only; it does not invoke HEC-RAS
        or RAS Mapper, and does not verify native preprocessing or hydraulic
        acceptance.

        Args:
            geom_file: Path to the plain-text HEC-RAS geometry file (``.g##``).
            name: Station name (up to 16 characters, unique in the file).
            from_location: Inlet connection mapping with either
                ``{"area": ...}``, ``{"river": ..., "reach": ..., "rs": ...}``,
                or ``{"pipe_node": ...}``.
            to_location: Outlet connection mapping using the same keys.
            groups: Non-empty sequence of pump group mappings. Each mapping
                requires ``name``, ``pumps`` (each with ``name``, ``on_elev``,
                ``off_elev``, and optional ``centerline=[(x, y), ...]``), and
                ``hq_curve=[(head, flow), ...]``. Optional keys: ``use_advanced``,
                ``inlet_width``, ``outlet_width``, ``width``.
            xy: Optional schematic ``(x, y)`` station coordinates. Defaults to
                the first pump centerline vertex when present.
            label_xy: Optional ``(x, y)`` label coordinates.
            reference: Optional reference water-surface location mapping.
            tw_min: Optional minimum tailwater elevation.
            create_backup: Create a ``.bak`` copy before writing. Defaults to True.

        Returns:
            Optional[Path]: Backup file path if ``create_backup=True``, else None.

        Raises:
            FileNotFoundError: If ``geom_file`` does not exist.
            ValueError: If inputs are invalid or a station with the same name
                already exists.
        """
        path = Path(geom_file)
        if not path.exists():
            raise FileNotFoundError(f"Geometry file not found: {path}")

        raw_bytes = path.read_bytes()
        newline = "\r\n" if b"\r\n" in raw_bytes else "\n"
        text = raw_bytes.decode("latin-1")
        records = _split_ras_records(text, keepends=True)
        spans = GeomPump._scan_station_spans(records)

        cleaned_name = _validate_fixed_text(name, "Pump station name", 16)
        if any(existing.lower() == cleaned_name.lower() for existing, _, _ in spans):
            raise ValueError(
                f"Pump station {cleaned_name!r} already exists in {path.name}"
            )

        block_records = GeomPump._format_station_block(
            cleaned_name,
            from_location,
            to_location,
            groups,
            xy=xy,
            label_xy=label_xy,
            reference=reference,
            tw_min=tw_min,
            newline=newline,
        )

        insert_at = GeomPump._find_insert_index(records, spans)
        # Ensure the preceding record ends with a newline before appending at EOF.
        if (
            insert_at > 0
            and not records[insert_at - 1].endswith(("\r\n", "\n", "\r"))
        ):
            records[insert_at - 1] = f"{records[insert_at - 1]}{newline}"

        updated = list(records[:insert_at]) + block_records + list(records[insert_at:])
        backup_path = GeomParser.create_backup(path) if create_backup else None
        _write_ras_text(path, "".join(updated), encoding="latin-1")
        logger.info(f"Added pump station '{cleaned_name}' to {path.name}")
        return backup_path

    @staticmethod
    @log_call
    def remove_pump_station(
        geom_file: Union[str, Path],
        name: str,
        *,
        create_backup: bool = True,
    ) -> Optional[Path]:
        """
        Remove a named ``Pump Station=`` block from a plain-text HEC-RAS geometry file.

        Args:
            geom_file: Path to the plain-text HEC-RAS geometry file (``.g##``).
            name: Pump station name to remove (case-insensitive match).
            create_backup: Create a ``.bak`` copy before writing. Defaults to True.

        Returns:
            Optional[Path]: Backup file path if ``create_backup=True``, else None.

        Raises:
            FileNotFoundError: If ``geom_file`` does not exist.
            KeyError: If no pump station with ``name`` exists in ``geom_file``.
        """
        path = Path(geom_file)
        if not path.exists():
            raise FileNotFoundError(f"Geometry file not found: {path}")

        target = str(name).strip()
        if not target:
            raise ValueError("Pump station name must be non-empty")

        text = path.read_bytes().decode("latin-1")
        records = _split_ras_records(text, keepends=True)
        spans = GeomPump._scan_station_spans(records)

        match = next(
            ((s_name, start, end) for s_name, start, end in spans if s_name.lower() == target.lower()),
            None,
        )
        if match is None:
            available = [s_name for s_name, _, _ in spans]
            raise KeyError(
                f"Pump station {target!r} not found in {path.name}. "
                f"Available pump stations: {available}"
            )

        _, start, end = match
        updated = list(records[:start]) + list(records[end:])
        backup_path = GeomParser.create_backup(path) if create_backup else None
        _write_ras_text(path, "".join(updated), encoding="latin-1")
        logger.info(f"Removed pump station '{target}' from {path.name}")
        return backup_path
