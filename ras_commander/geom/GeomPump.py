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
import re
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple, Union

import pandas as pd

from .._ras_text import (
    _normalize_ras_newlines,
    _replace_ras_bytes,
    _split_ras_records,
)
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


_EOL = ("\r\n", "\n", "\r")
_NUMERIC_ROW = re.compile(r"^[0-9eE+\-.\s]+$")


def _read_geometry_text(path: Path) -> Tuple[str, str]:
    """Return ``(text, encoding)`` using the geometry's own text encoding.

    Follows the geometry editor's policy: strict UTF-8 first, then legacy
    CP1252. Bytes CP1252 leaves undefined fall back to Latin-1, which maps
    every byte, so the decode/encode round trip is always lossless.
    """
    raw = path.read_bytes()
    for encoding in ("utf-8", "cp1252", "latin-1"):
        try:
            return raw.decode(encoding), encoding
        except UnicodeDecodeError:
            continue
    raise AssertionError("latin-1 decodes every byte sequence")  # pragma: no cover


def _encoded_width(text: str, field: str, encoding: str) -> int:
    try:
        return len(text.encode(encoding))
    except UnicodeEncodeError as exc:
        raise ValueError(
            f"{field} {text!r} cannot be encoded in the geometry file's "
            f"{encoding} encoding"
        ) from exc


def _pad(text: str, width: int, encoding: str) -> str:
    """Left-justify ``text`` to ``width`` encoded bytes."""
    return text + " " * max(width - len(text.encode(encoding)), 0)


def _validate_fixed_text(
    value: str, field: str, max_len: int, encoding: str = "latin-1"
) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field} must be a string, got {type(value).__name__}")
    cleaned = value.strip()
    if not cleaned:
        raise ValueError(f"{field} must be non-empty")
    if any(ch in cleaned for ch in (",", "\r", "\n")):
        raise ValueError(f"{field} {cleaned!r} cannot contain commas or newlines")
    width = _encoded_width(cleaned, field, encoding)
    if width > max_len:
        raise ValueError(
            f"{field} {cleaned!r} exceeds HEC-RAS {max_len}-character limit "
            f"({width} encoded bytes in {encoding})"
        )
    return cleaned


def _description_mask(records: Sequence[str]) -> List[bool]:
    """Mark records inside ``BEGIN DESCRIPTION`` ... ``END DESCRIPTION`` blocks.

    Description text is free-form. As in ``GeomCrossSection``, a BEGIN with no
    END before the next BEGIN does not open a description, so an unterminated
    block cannot hide the records that follow it.
    """
    mask = [False] * len(records)
    n = len(records)
    i = 0
    while i < n:
        if not records[i].startswith("BEGIN DESCRIPTION"):
            i += 1
            continue
        end = None
        for j in range(i + 1, n):
            if records[j].startswith("END DESCRIPTION"):
                end = j
                break
            if records[j].startswith("BEGIN DESCRIPTION"):
                break
        if end is None:
            i += 1
            continue
        for k in range(i, end + 1):
            mask[k] = True
        i = end + 1
    return mask


def _read_table(
    records: Sequence[str],
    header_idx: int,
    count: int,
    *,
    pairs_per_row: int,
    column_width: int,
    label: str,
    station: str,
) -> List[float]:
    """Read the ``ceil(count / pairs_per_row)`` rows that follow a table header.

    Every counted row must belong to the declared table: a missing row, a
    header or any other record appearing early, or a row holding more or fewer
    values than declared raises ``ValueError``.
    """
    n_rows = math.ceil(count / pairs_per_row)
    rows = records[header_idx + 1 : header_idx + 1 + n_rows]
    if len(rows) < n_rows:
        raise ValueError(
            f"Pump station {station!r}: {label} declares {count} pairs but the "
            f"file ends after {len(rows)} of {n_rows} table rows"
        )
    values: List[float] = []
    for row_no, record in enumerate(rows):
        line = record.rstrip("\r\n")
        if not line.strip() or not _NUMERIC_ROW.match(line):
            raise ValueError(
                f"Pump station {station!r}: {label} declares {count} pairs "
                f"({n_rows} rows) but row {row_no + 1} is not table data: {line!r}"
            )
        expected = 2 * pairs_per_row
        if row_no == n_rows - 1:
            expected = 2 * count - 2 * pairs_per_row * (n_rows - 1)
        row_values = GeomParser.parse_fixed_width(line, column_width=column_width)
        if len(row_values) != expected:
            raise ValueError(
                f"Pump station {station!r}: {label} row {row_no + 1} holds "
                f"{len(row_values)} values, expected {expected}"
            )
        values.extend(row_values)
    return values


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
    encoding: str = "latin-1",
) -> str:
    if location is None:
        if require_target:
            raise ValueError(
                f"{prefix} requires either (river, reach, rs), area, or pipe_node; "
                "got None"
            )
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
        river = _validate_fixed_text(river, f"{prefix} river", 16, encoding)
    if reach:
        reach = _validate_fixed_text(reach, f"{prefix} reach", 16, encoding)
    if rs:
        rs = _validate_fixed_text(rs, f"{prefix} rs", 8, encoding)
    if area:
        area = _validate_fixed_text(area, f"{prefix} area", 16, encoding)
    if pipe_node:
        pipe_node = _validate_fixed_text(
            pipe_node, f"{prefix} pipe_node", 32, encoding
        )
    if any(ch in flag for ch in (",", "\r", "\n")):
        raise ValueError(f"{prefix} flag cannot contain commas or newlines")

    if has_1d and flag == "":
        flag = "0"

    base = (
        f"{prefix}{_pad(river, 16, encoding)},{_pad(reach, 16, encoding)},"
        f"{_pad(rs, 8, encoding)},{_pad(area, 16, encoding)},{flag}"
    )
    if pipe_node:
        return f"{base},{_pad(pipe_node, 32, encoding)}"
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
        mask = _description_mask(records)
        i = 0
        n = len(records)
        while i < n:
            stripped = records[i].rstrip("\r\n")
            if mask[i] or not stripped.startswith("Pump Station="):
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
                    _read_table(
                        records, i, count, pairs_per_row=2, column_width=16,
                        label="centerline", station=station_name,
                    )
                    i += 1 + math.ceil(count / 2)
                    continue
                if line.startswith("Pump Station Group HQ="):
                    count = _parse_count_header(
                        line[len("Pump Station Group HQ=") :],
                        "Pump Station Group HQ=",
                    )
                    _read_table(
                        records, i, count, pairs_per_row=5, column_width=8,
                        label="HQ curve", station=station_name,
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
                raw_vals = _read_table(
                    records, i, count, pairs_per_row=2, column_width=16,
                    label="centerline", station=name,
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
                raw_vals = _read_table(
                    records, i, count, pairs_per_row=5, column_width=8,
                    label="HQ curve", station=name,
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
        encoding: str = "latin-1",
    ) -> List[str]:
        station_name = _validate_fixed_text(name, "Pump station name", 16, encoding)
        if not groups:
            raise ValueError("groups must contain at least one pump group")

        from_line = _format_endpoint_line(
            "Pump Station From=", from_location, require_target=True,
            encoding=encoding,
        )
        to_line = _format_endpoint_line(
            "Pump Station To=", to_location, require_target=True,
            encoding=encoding,
        )
        ref_line = _format_endpoint_line(
            "Pump Station Reference=", reference, require_target=False,
            encoding=encoding,
        )

        # Resolve station XY: explicit xy, else first centerline point if present.
        resolved_xy = xy
        if resolved_xy is None:
            for grp in groups:
                for pump in grp.get("pumps", ()):
                    cl = pump.get("centerline")
                    if cl is not None and len(cl) > 0:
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
            f"Pump Station={_pad(station_name, 16, encoding)},{sx},{sy},,,{lx},{ly}",
            from_line,
            to_line,
            ref_line,
        ]
        if tw_min is not None:
            lines.append(f"Pump Station TW Min={_format_number(tw_min)}")

        for group in groups:
            gname = _validate_fixed_text(
                group.get("name", ""), "Pump group name", 16, encoding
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
                    f"Pump Station Group={_pad(gname, 16, encoding)},{use_advanced},"
                    f"{inlet_w},{outlet_w},{_format_number(width_val)}"
                )
            else:
                lines.append(
                    f"Pump Station Group={_pad(gname, 16, encoding)},{use_advanced},"
                    f"{inlet_w},{outlet_w}"
                )

            pumps = group.get("pumps")
            if not pumps:
                raise ValueError(
                    f"Pump group {gname!r} must contain at least one pump"
                )
            for pump in pumps:
                pname = _validate_fixed_text(
                    pump.get("name", ""), "Pump name", 16, encoding
                )
                if "on_elev" not in pump or "off_elev" not in pump:
                    raise ValueError(
                        f"Pump {pname!r} requires 'on_elev' and 'off_elev'"
                    )
                on_str = _format_number(pump["on_elev"])
                off_str = _format_number(pump["off_elev"])
                lines.append(
                    f"Pump Station Group Pump={_pad(pname, 16, encoding)},"
                    f"{on_str},{off_str}"
                )

                # An empty centerline means "no stored GIS line", which is how
                # get_pump_stations reports pumps without one.
                centerline = pump.get("centerline")
                pts = list(centerline) if centerline is not None else []
                if pts:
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
        return [f"{line}\r\n" for line in lines]

    @staticmethod
    def _find_insert_index(
        records: Sequence[str], spans: Sequence[Tuple[str, int, int]]
    ) -> int:
        if spans:
            return spans[-1][2]
        mask = _description_mask(records)
        for idx, rec in enumerate(records):
            if mask[idx]:
                continue
            stripped = rec.rstrip("\r\n")
            if any(stripped.startswith(prefix) for prefix in _INSERT_BEFORE_PREFIXES):
                return idx
        return len(records)

    @staticmethod
    def _encode_payload(records: Sequence[str], encoding: str, path: Path) -> bytes:
        """CRLF-normalize and encode the full file before any write begins."""
        try:
            return _normalize_ras_newlines("".join(records)).encode(encoding)
        except UnicodeEncodeError as exc:
            raise ValueError(
                f"{path.name} cannot be encoded as {encoding}; no changes were written"
            ) from exc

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

        text, _ = _read_geometry_text(path)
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

        text, encoding = _read_geometry_text(path)
        records = _split_ras_records(text, keepends=True)
        spans = GeomPump._scan_station_spans(records)

        cleaned_name = _validate_fixed_text(name, "Pump station name", 16, encoding)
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
            encoding=encoding,
        )

        insert_at = GeomPump._find_insert_index(records, spans)
        # Appending after an unterminated final record needs a separator, but
        # the file's terminal-newline state (none) is preserved: the new block
        # carries no trailing blank separator or final line ending.
        if (
            insert_at > 0
            and insert_at == len(records)
            and not records[insert_at - 1].endswith(_EOL)
        ):
            records[insert_at - 1] = f"{records[insert_at - 1]}\r\n"
            block_records = block_records[:-1]
            block_records[-1] = block_records[-1].rstrip("\r\n")

        updated = list(records[:insert_at]) + block_records + list(records[insert_at:])
        # Normalize and encode the complete payload before touching the file, so
        # a failure leaves the geometry unchanged; then publish atomically.
        payload = GeomPump._encode_payload(updated, encoding, path)
        backup_path = GeomParser.create_backup(path) if create_backup else None
        _replace_ras_bytes(path, payload)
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

        text, encoding = _read_geometry_text(path)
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
        # A block that ends the file without a final line ending was appended to
        # an unterminated file: restore that terminal-newline state.
        if (
            start > 0
            and end == len(records)
            and not records[end - 1].endswith(_EOL)
        ):
            updated[-1] = updated[-1].rstrip("\r\n")
        payload = GeomPump._encode_payload(updated, encoding, path)
        backup_path = GeomParser.create_backup(path) if create_backup else None
        _replace_ras_bytes(path, payload)
        logger.info(f"Removed pump station '{target}' from {path.name}")
        return backup_path
