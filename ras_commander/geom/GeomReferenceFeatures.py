"""
GeomReferenceFeatures: Insert reference lines and reference points into
HEC-RAS plain text geometry files (.g##).

Reference lines act as virtual cross sections in 2D models, enabling
integrated flow extraction for calibration against streamflow gauges.
Reference points provide WSE/depth extraction at specific cell locations.

Format discovered from BayouConway production model (2026-04-08):
  Reference Line: keyword-value pairs + fixed-width coordinate block
  Reference Point: native Reference Point Name/Position records

All methods are static. Do not instantiate.
"""

import math
import shutil
from pathlib import Path
from typing import Any, Callable, List, Mapping, Optional, Sequence, Union

import numpy as np

from .._ras_text import _write_ras_text
from ..Decorators import log_call
from ..LoggingConfig import get_logger
from .GeomParser import GeomParser
from .GeomStorage import GeomStorage

logger = get_logger(__name__)


_REFERENCE_LINE_NAME_BYTES = 40
_REFERENCE_LINE_STORAGE_AREA_BYTES = 16
_REFERENCE_LINE_HEADER_PREFIXES = (
    "Reference Line Name=",
    "Reference Line Storage Area=",
    "Reference Line Start Position=",
    "Reference Line Middle Position=",
    "Reference Line End Position=",
    "Reference Line Arc=",
)


def _validate_reference_line_field(
    value: Any, field_name: str, max_bytes: int, *, allow_commas: bool = False,
    encoding: str = "utf-8",
) -> str:
    """Normalize a fixed-width reference-line field without truncating it."""
    normalized = str(value).strip()
    if not normalized:
        raise ValueError(f"{field_name} must be non-empty")
    forbidden = "=\r\n" if allow_commas else ",=\r\n"
    invalid = {char for char in normalized if char in forbidden or ord(char) < 32}
    if invalid:
        raise ValueError(
            f"{field_name} contains invalid characters {invalid!r}: {normalized!r}"
        )
    encoded_length = len(normalized.encode(encoding))
    if encoded_length > max_bytes:
        raise ValueError(
            f"{field_name} must be at most {max_bytes} {encoding.upper()} bytes; "
            f"got {encoded_length}"
        )
    return normalized


def _parse_reference_line_coordinates(
    file_lines: List[str],
    start: int,
    point_count: int,
    block_start: int,
    *,
    feature_label: str = "Reference line",
) -> tuple[List[tuple[float, float]], int]:
    """Parse an exact 16-character-field polyline coordinate payload."""
    coordinates: List[tuple[float, float]] = []
    coordinate_line_count = (point_count + 1) // 2
    for offset in range(coordinate_line_count):
        line_index = start + offset
        if line_index >= len(file_lines):
            raise ValueError(
                f"{feature_label} at line {block_start + 1} has truncated coordinates"
            )
        raw_line = file_lines[line_index].rstrip("\r\n")
        points_on_line = min(2, point_count - len(coordinates))
        scalar_count = points_on_line * 2
        expected_width = scalar_count * 16
        if len(raw_line) < expected_width or raw_line[expected_width:].strip():
            raise ValueError(
                f"{feature_label} at line {block_start + 1} has a malformed "
                f"fixed-width coordinate line at line {line_index + 1}"
            )

        values: List[float] = []
        for field_index in range(scalar_count):
            field_start = field_index * 16
            raw_value = raw_line[field_start : field_start + 16].strip()
            try:
                value = float(raw_value)
            except ValueError as exc:
                raise ValueError(
                    f"{feature_label} at line {block_start + 1} has an invalid "
                    f"coordinate at line {line_index + 1}"
                ) from exc
            if not math.isfinite(value):
                raise ValueError(
                    f"{feature_label} at line {block_start + 1} has a non-finite "
                    f"coordinate at line {line_index + 1}"
                )
            values.append(value)

        coordinates.extend(
            (values[index], values[index + 1])
            for index in range(0, len(values), 2)
        )
    return coordinates, start + coordinate_line_count


def _reference_line_blocks(file_lines: List[str], *, encoding: str = "utf-8") -> List[dict]:
    """Strictly parse reference-line blocks and return their exact extents."""
    blocks: List[dict] = []
    idx = 0
    while idx < len(file_lines):
        stripped = file_lines[idx].rstrip("\r\n")
        if not stripped.startswith("Reference Line Name="):
            idx += 1
            continue

        start = idx
        if start + len(_REFERENCE_LINE_HEADER_PREFIXES) > len(file_lines):
            raise ValueError(f"Reference line at line {start + 1} has a truncated header")

        header_values: List[str] = []
        for offset, prefix in enumerate(_REFERENCE_LINE_HEADER_PREFIXES):
            line_index = start + offset
            current = file_lines[line_index].rstrip("\r\n")
            if not current.startswith(prefix):
                raise ValueError(
                    f"Reference line at line {start + 1} is missing "
                    f"{prefix[:-1]!r} at line {line_index + 1}"
                )
            header_values.append(current.split("=", 1)[1].strip())

        name = _validate_reference_line_field(
            header_values[0],
            "reference line name",
            _REFERENCE_LINE_NAME_BYTES,
            allow_commas=True,
            encoding=encoding,
        )
        storage_area = _validate_reference_line_field(
            header_values[1],
            "reference line storage area",
            _REFERENCE_LINE_STORAGE_AREA_BYTES,
            encoding=encoding,
        )
        try:
            point_count = int(header_values[5])
        except ValueError as exc:
            raise ValueError(
                f"Reference line at line {start + 1} has an invalid arc count"
            ) from exc
        if point_count < 2:
            raise ValueError(
                f"Reference line at line {start + 1} must contain at least two points"
            )

        coordinates, terminator_index = _parse_reference_line_coordinates(
            file_lines,
            start + len(_REFERENCE_LINE_HEADER_PREFIXES),
            point_count,
            start,
        )
        if terminator_index >= len(file_lines) or not file_lines[
            terminator_index
        ].rstrip("\r\n").startswith("Reference Line Text Position="):
            raise ValueError(
                f"Reference line at line {start + 1} is missing its text-position "
                "terminator"
            )
        idx = terminator_index + 1
        blocks.append(
            {
                "name": name,
                "storage_area": storage_area,
                "coordinates": coordinates,
                "start": start,
                "end": idx,
            }
        )
    return blocks


def _require_unique_2d_storage_area(file_lines: List[str], storage_area: str) -> None:
    """Require exactly one existing storage-area block marked as a 2D flow area."""
    matches = [
        block
        for block in GeomStorage._iter_storage_area_blocks(file_lines)
        if GeomStorage._extract_storage_area_name(block[2][0]) == storage_area
    ]
    if not matches:
        raise ValueError(f"2D flow area not found: {storage_area}")
    if len(matches) > 1:
        raise ValueError(
            f"2D flow area {storage_area!r} is declared {len(matches)} times"
        )
    if not GeomStorage._inspect_storage_area_block(matches[0][2])["is_2d"]:
        raise ValueError(f"{storage_area!r} is not a 2D flow area")


def _reference_line_insert_index(file_lines: List[str]) -> int:
    """Choose the canonical reference-line insertion point."""
    last_bc_line_idx = -1
    first_existing_refline_idx = -1
    first_ic_point_idx = -1
    first_lcmann_idx = -1
    for idx, line in enumerate(file_lines):
        stripped = line.rstrip("\r\n")
        if stripped.startswith("BC Line Text Position="):
            last_bc_line_idx = idx
        if (
            stripped.startswith("Reference Line Name=")
            and first_existing_refline_idx == -1
        ):
            first_existing_refline_idx = idx
        if stripped.startswith(("IC Point Name=", "Reference Point Name=")) and first_ic_point_idx == -1:
            first_ic_point_idx = idx
        if stripped.startswith("LCMann ") and first_lcmann_idx == -1:
            first_lcmann_idx = idx

    if first_existing_refline_idx >= 0:
        return first_existing_refline_idx
    if last_bc_line_idx >= 0:
        return last_bc_line_idx + 1
    if first_ic_point_idx >= 0:
        return first_ic_point_idx
    if first_lcmann_idx >= 0:
        return first_lcmann_idx
    return len(file_lines)


def _format_coord_line(values: List[float], width: int = 16) -> str:
    """Format coordinate values into fixed-width fields, 4 values per line."""
    parts = []
    for v in values:
        s = f"{v:.10g}"
        parts.append(s.rjust(width))
    return "".join(parts)


def _build_reference_line_block(
    name: str,
    storage_area: str,
    coordinates: np.ndarray,
) -> List[str]:
    """
    Build a reference line plain text block.

    Format (from BayouConway production model):
        Reference Line Name=<name padded to 40>
        Reference Line Storage Area=<SA padded to 16>
        Reference Line Start Position= X , Y
        Reference Line Middle Position= Xmid , Ymid
        Reference Line End Position= X , Y
        Reference Line Arc= N
        <fixed-width coordinates, 2 x,y pairs per line>
        Reference Line Text Position= 1.79769313486232E+308 , 1.79769313486232E+308
    """
    coords = np.asarray(coordinates, dtype=np.float64)
    n_pts = len(coords)

    x_start, y_start = coords[0]
    x_end, y_end = coords[-1]
    mid_idx = n_pts // 2
    x_mid, y_mid = coords[mid_idx]

    lines = []
    lines.append("Reference Line Name=" + name + " " * (40 - len(name.encode("utf-8"))))
    lines.append("Reference Line Storage Area=" + storage_area + " " * (16 - len(storage_area.encode("utf-8"))))
    lines.append(
        f"Reference Line Start Position= {x_start} , {y_start} "
    )
    lines.append(
        f"Reference Line Middle Position= {x_mid} , {y_mid} "
    )
    lines.append(
        f"Reference Line End Position= {x_end} , {y_end} "
    )
    lines.append(f"Reference Line Arc= {n_pts} ")

    # Coordinate block: 4 values per line (x1,y1,x2,y2), 16 chars each
    flat_values = coords.flatten().tolist()
    values_per_line = 4  # 2 x,y pairs
    for i in range(0, len(flat_values), values_per_line):
        chunk = flat_values[i : i + values_per_line]
        lines.append(_format_coord_line(chunk))

    lines.append(
        "Reference Line Text Position="
        " 1.79769313486232E+308 , 1.79769313486232E+308 "
    )

    return lines


def _build_reference_point_block(name: str, x: float, y: float) -> List[str]:
    """Native 6.6/7.0.1 two-line record, with a 40-byte name field."""
    return [
        "Reference Point Name=" + name + " " * (40 - len(name.encode("utf-8"))),
        f"Reference Point Position={x},{y}",
    ]


def _reference_point_records(file_lines: List[str]) -> List[dict]:
    records = []
    names = set()
    for i, line in enumerate(file_lines):
        if not line.startswith("Reference Point Name="):
            continue
        # The name is the rest of its own record, so a comma is unambiguous; HEC-RAS
        # 6.6 computes such points and keeps the names verbatim in the HDF.
        name = _validate_reference_line_field(
            line.split("=", 1)[1].strip(), "point name", 40, allow_commas=True
        )
        if name in names:
            raise ValueError(f"Duplicate native reference point name {name!r}")
        names.add(name)
        if i + 1 >= len(file_lines) or not file_lines[i + 1].startswith("Reference Point Position="):
            raise ValueError(f"Native reference point {name!r} is missing its Position record")
        xy = file_lines[i + 1].split("=", 1)[1].strip().split(",")
        if len(xy) != 2:
            raise ValueError(f"Native reference point {name!r} requires exactly X,Y")
        x, y = map(float, xy)
        if not math.isfinite(x) or not math.isfinite(y):
            raise ValueError(f"Native reference point {name!r} has non-finite coordinates")
        records.append(dict(name=name, x=x, y=y))
    return records


def _point_xy(point: Any) -> tuple[float, float]:
    """Return x/y from a Shapely point-like object."""
    return (float(point.x), float(point.y))


def _resolve_name_column(frame: Any, name_column: str) -> Optional[str]:
    """Find a usable name column, preferring common RAS/GIS spellings."""
    if not hasattr(frame, "columns"):
        return None

    columns = list(frame.columns)
    if name_column in columns:
        return name_column

    for candidate in ("Name", "name", "profile_name", "line_name", "id"):
        if candidate in columns:
            return candidate

    return None


def _as_linestring(geometry: Any) -> Any:
    """Normalize a supported geometry/coordinate input to one LineString."""
    from shapely.geometry import LineString
    from shapely.ops import linemerge

    geom_type = getattr(geometry, "geom_type", None)
    if geom_type == "LineString":
        return geometry

    if geom_type == "MultiLineString":
        merged = linemerge(geometry)
        if getattr(merged, "geom_type", None) == "LineString":
            return merged
        raise ValueError(
            "MultiLineString inputs must merge to one continuous line"
        )

    coords = np.asarray(geometry, dtype=float)
    if coords.ndim == 2 and coords.shape[1] == 2 and len(coords) >= 2:
        return LineString(coords)

    raise ValueError(
        "Longitudinal line geometry must be a LineString, mergeable "
        "MultiLineString, or (N, 2) coordinate array"
    )


def _coerce_longitudinal_line_records(
    longitudinal_lines: Any,
    longitudinal_line_name: Optional[str],
    name_column: str,
) -> List[dict]:
    """Normalize supported line inputs to named LineString records."""
    from shapely.geometry import LineString

    records = []

    if hasattr(longitudinal_lines, "geometry"):
        if len(longitudinal_lines) == 0:
            raise ValueError("longitudinal_lines GeoDataFrame is empty")

        resolved_name_column = _resolve_name_column(longitudinal_lines, name_column)
        rows = longitudinal_lines
        if longitudinal_line_name is not None:
            if resolved_name_column is None:
                raise ValueError(
                    "longitudinal_line_name was provided, but no name column "
                    "was found in longitudinal_lines"
                )
            mask = (
                longitudinal_lines[resolved_name_column]
                .astype(str)
                .eq(str(longitudinal_line_name))
            )
            rows = longitudinal_lines[mask]
            if len(rows) == 0:
                raise ValueError(
                    f"Longitudinal line '{longitudinal_line_name}' not found "
                    f"in column '{resolved_name_column}'"
                )

        for idx, row in rows.iterrows():
            if resolved_name_column is not None:
                raw_name = row.get(resolved_name_column, None)
            else:
                raw_name = longitudinal_line_name or f"Line_{idx + 1}"
            records.append(
                {
                    "name": str(raw_name).strip() or f"Line_{idx + 1}",
                    "geometry": _as_linestring(row.geometry),
                }
            )

        return records

    if getattr(longitudinal_lines, "geom_type", None) in {
        "LineString",
        "MultiLineString",
    }:
        records.append(
            {
                "name": longitudinal_line_name or "Longitudinal_Line",
                "geometry": _as_linestring(longitudinal_lines),
            }
        )
        return records

    if isinstance(longitudinal_lines, dict):
        items = [longitudinal_lines]
    else:
        try:
            coords = np.asarray(longitudinal_lines, dtype=float)
            if coords.ndim == 2 and coords.shape[1] == 2:
                return [
                    {
                        "name": longitudinal_line_name or "Longitudinal_Line",
                        "geometry": LineString(coords),
                    }
                ]
        except (TypeError, ValueError):
            pass
        items = list(longitudinal_lines)

    for idx, item in enumerate(items):
        if not isinstance(item, dict):
            raise ValueError(
                "longitudinal_lines list inputs must contain dictionaries "
                "with 'geometry' or 'coordinates'"
            )

        raw_name = (
            item.get(name_column)
            or item.get("Name")
            or item.get("name")
            or item.get("profile_name")
            or item.get("line_name")
            or longitudinal_line_name
            or f"Line_{idx + 1}"
        )
        item_name = str(raw_name).strip()
        if (
            longitudinal_line_name is not None
            and item_name != str(longitudinal_line_name)
        ):
            continue

        geometry = item.get("geometry", item.get("coordinates"))
        if geometry is None:
            raise ValueError(
                f"Longitudinal line '{item_name}' is missing geometry or coordinates"
            )
        records.append({"name": item_name, "geometry": _as_linestring(geometry)})

    if longitudinal_line_name is not None and not records:
        raise ValueError(f"Longitudinal line '{longitudinal_line_name}' not found")

    if not records:
        raise ValueError("No longitudinal lines were provided")

    return records


def _station_values(
    line_length: float,
    spacing: float,
    start_station: float,
    end_station: Optional[float],
    include_end: bool,
) -> List[float]:
    """Return station locations along a line."""
    if spacing <= 0:
        raise ValueError(f"spacing must be positive, got {spacing}")
    if line_length <= 0:
        raise ValueError("Longitudinal line length must be positive")

    start = float(start_station)
    if start < 0:
        raise ValueError("start_station must be non-negative")

    end = line_length if end_station is None else float(end_station)
    if end < start:
        raise ValueError("end_station must be greater than or equal to start_station")
    if end > line_length:
        raise ValueError(
            f"end_station ({end}) exceeds line length ({line_length})"
        )

    stations = []
    station = start
    tolerance = max(abs(spacing) * 1.0e-9, 1.0e-9)
    while station <= end + tolerance:
        stations.append(min(station, end))
        station += spacing

    if include_end and (
        not stations or abs(stations[-1] - end) > tolerance
    ):
        stations.append(end)

    return stations


def _tangent_angle_degrees(
    line: Any,
    station: float,
    sample_distance: float,
) -> float:
    """Return local tangent angle in degrees at a station along a line."""
    line_length = float(line.length)
    delta = min(max(float(sample_distance), 1.0e-9), line_length)
    start = max(0.0, float(station) - delta)
    end = min(line_length, float(station) + delta)

    if end <= start:
        if station <= 0:
            end = min(line_length, delta)
        else:
            start = max(0.0, line_length - delta)

    p0 = line.interpolate(start)
    p1 = line.interpolate(end)
    dx = float(p1.x - p0.x)
    dy = float(p1.y - p0.y)
    if abs(dx) <= 1.0e-12 and abs(dy) <= 1.0e-12:
        coords = list(line.coords)
        dx = float(coords[-1][0] - coords[0][0])
        dy = float(coords[-1][1] - coords[0][1])

    if abs(dx) <= 1.0e-12 and abs(dy) <= 1.0e-12:
        raise ValueError("Cannot determine tangent for zero-length line")

    return math.degrees(math.atan2(dy, dx))


def _line_coordinates_from_angle(
    x: float,
    y: float,
    angle_degrees: float,
    total_length: float,
) -> List[tuple[float, float]]:
    """Build two-point line coordinates centered at x/y."""
    half_length = float(total_length) / 2.0
    theta = math.radians(float(angle_degrees))
    dx = math.cos(theta) * half_length
    dy = math.sin(theta) * half_length
    return [(x - dx, y - dy), (x + dx, y + dy)]


class GeomReferenceFeatures:
    """Insert reference lines and reference points into .g## geometry files."""

    @staticmethod
    @log_call
    def generate_reference_lines_from_longitudinal_line(
        longitudinal_lines: Any,
        spacing: float,
        line_length: float,
        *,
        longitudinal_line_name: Optional[str] = None,
        name_column: str = "Name",
        name_template: str = "{source_name}_Ref_{index:03d}",
        start_station: float = 0.0,
        end_station: Optional[float] = None,
        include_end: bool = False,
        tangent_sample_distance: Optional[float] = None,
        extend_by: float = 0.0,
        orientation: str = "normal",
        orientation_plan_hdf: Optional[Union[str, Path]] = None,
        orientation_time_index: Union[int, str] = -1,
        orientation_query_method: str = "nearest",
        orientation_angle_callback: Optional[Callable[[dict], Optional[float]]] = None,
        orientation_fallback: str = "normal",
        velocity_min: float = 1.0e-6,
        depth_min: float = 0.0,
        ras_object: Optional[Any] = None,
        storage_area: Optional[str] = None,
    ) -> List[dict]:
        """
        Generate transverse reference lines along longitudinal/profile lines.

        This creates the same ``{"name", "coordinates"}`` dictionaries accepted
        by :meth:`add_reference_lines`, so callers can review the generated
        transects before writing them to a HEC-RAS plain text geometry file.

        Args:
            longitudinal_lines: A Shapely LineString, GeoDataFrame, coordinate
                array, dict with ``geometry``/``coordinates``, or list of those
                dicts. GeoDataFrame rows can be selected by name.
            spacing: Station interval along each longitudinal line, in model
                units.
            line_length: Generated transverse reference-line length, in model
                units.
            longitudinal_line_name: Optional name of the source line to select
                from GeoDataFrame/list inputs.
            name_column: Preferred source-name column for GeoDataFrame inputs.
            name_template: Format string for generated line names. Available
                fields are ``source_name``, ``index``, ``global_index``,
                ``station``, and ``station_int``.
            start_station: First station along the source line.
            end_station: Last station along the source line. Defaults to the
                source line length.
            include_end: Include ``end_station`` even when it is not on the
                regular spacing interval.
            tangent_sample_distance: Half-window used to compute the local
                tangent direction. Defaults to half the spacing.
            extend_by: Extra length added to each side of the generated line.
            orientation: ``"normal"`` for perpendicular to source line,
                ``"velocity"`` for perpendicular to sampled velocity vector,
                or ``"depth_velocity"`` for velocity orientation only where
                sampled depth exceeds ``depth_min``.
            orientation_plan_hdf: Plan/result HDF used when ``orientation`` is
                ``"velocity"`` or ``"depth_velocity"``.
            orientation_time_index: Time index passed to ``HdfResultsQuery``.
            orientation_query_method: Query method passed to ``HdfResultsQuery``.
            orientation_angle_callback: Optional callable receiving a context
                dict and returning a reference-line angle in degrees. Returning
                ``None`` keeps the normal or velocity-derived angle.
            orientation_fallback: ``"normal"`` or ``"raise"`` when sampled
                velocity/depth data are unavailable at a station.
            velocity_min: Minimum sampled velocity magnitude for velocity-based
                orientation.
            depth_min: Minimum sampled depth for ``"depth_velocity"``.
            ras_object: Optional ``RasPrj`` object for HDF result queries.
            storage_area: Optional 2D flow area name included in returned
                metadata for review.

        Returns:
            List of reference-line dictionaries. Each dictionary includes
            ``name`` and ``coordinates`` for writing, plus station/orientation
            metadata for review.

        Example:
            >>> ref_lines = GeomReferenceFeatures.generate_reference_lines_from_longitudinal_line(
            ...     centerlines_gdf,
            ...     longitudinal_line_name="Main River",
            ...     spacing=500,
            ...     line_length=1500,
            ... )
            >>> GeomReferenceFeatures.add_reference_lines("model.g01", ref_lines, "Perimeter 1")
        """
        if line_length <= 0:
            raise ValueError(f"line_length must be positive, got {line_length}")
        if extend_by < 0:
            raise ValueError("extend_by must be non-negative")

        normalized_orientation = str(orientation).strip().lower()
        valid_orientations = {"normal", "velocity", "depth_velocity"}
        if normalized_orientation not in valid_orientations:
            raise ValueError(
                f"orientation must be one of {sorted(valid_orientations)}, "
                f"got '{orientation}'"
            )

        normalized_fallback = str(orientation_fallback).strip().lower()
        if normalized_fallback not in {"normal", "raise"}:
            raise ValueError("orientation_fallback must be 'normal' or 'raise'")

        if (
            normalized_orientation in {"velocity", "depth_velocity"}
            and orientation_plan_hdf is None
        ):
            raise ValueError(
                "orientation_plan_hdf is required for velocity-based orientation"
            )

        records = _coerce_longitudinal_line_records(
            longitudinal_lines,
            longitudinal_line_name,
            name_column,
        )

        generated_lines = []
        global_index = 1
        total_length = float(line_length) + 2.0 * float(extend_by)

        for record in records:
            source_name = str(record["name"])
            source_line = record["geometry"]
            source_length = float(source_line.length)
            stations = _station_values(
                source_length,
                float(spacing),
                float(start_station),
                end_station,
                bool(include_end),
            )
            if not stations:
                continue

            sample_distance = (
                float(tangent_sample_distance)
                if tangent_sample_distance is not None
                else max(float(spacing) / 2.0, source_length * 1.0e-6)
            )

            station_points = [
                source_line.interpolate(station) for station in stations
            ]
            velocity_samples = GeomReferenceFeatures._sample_velocity_orientation(
                station_points,
                orientation=normalized_orientation,
                orientation_plan_hdf=orientation_plan_hdf,
                orientation_time_index=orientation_time_index,
                orientation_query_method=orientation_query_method,
                orientation_fallback=normalized_fallback,
                velocity_min=velocity_min,
                depth_min=depth_min,
                ras_object=ras_object,
            )

            for line_index, (station, point) in enumerate(
                zip(stations, station_points),
                start=1,
            ):
                x, y = _point_xy(point)
                tangent_angle = _tangent_angle_degrees(
                    source_line,
                    station,
                    sample_distance,
                )
                normal_angle = tangent_angle + 90.0
                selected_angle = normal_angle
                orientation_method = "normal"

                velocity_sample = velocity_samples[line_index - 1]
                velocity_angle = velocity_sample.get("orientation_angle")
                if velocity_angle is not None and np.isfinite(velocity_angle):
                    selected_angle = float(velocity_angle)
                    orientation_method = normalized_orientation
                elif normalized_orientation in {"velocity", "depth_velocity"}:
                    if normalized_fallback == "raise":
                        raise ValueError(
                            "Velocity-based orientation was unavailable at "
                            f"station {station:g} on '{source_name}'"
                        )
                    orientation_method = "normal_fallback"

                context = {
                    "source_name": source_name,
                    "source_geometry": source_line,
                    "index": line_index,
                    "global_index": global_index,
                    "station": float(station),
                    "point": point,
                    "x": x,
                    "y": y,
                    "tangent_angle": float(tangent_angle),
                    "normal_angle": float(normal_angle),
                    "orientation_angle": float(selected_angle),
                    "orientation_method": orientation_method,
                    "velocity_sample": velocity_sample,
                }
                if orientation_angle_callback is not None:
                    callback_angle = orientation_angle_callback(context)
                    if callback_angle is not None:
                        selected_angle = float(callback_angle)
                        orientation_method = "callback"
                        context["orientation_angle"] = selected_angle
                        context["orientation_method"] = orientation_method

                name = name_template.format(
                    source_name=source_name,
                    index=line_index,
                    global_index=global_index,
                    station=float(station),
                    station_int=int(round(float(station))),
                )
                coords = _line_coordinates_from_angle(
                    x,
                    y,
                    selected_angle,
                    total_length,
                )
                generated_lines.append(
                    {
                        "name": str(name),
                        "coordinates": coords,
                        "storage_area": storage_area,
                        "source_name": source_name,
                        "station": float(station),
                        "line_length": float(total_length),
                        "orientation": orientation_method,
                        "orientation_angle": float(selected_angle),
                        "tangent_angle": float(tangent_angle),
                        "center": (x, y),
                        "velocity_sample": velocity_sample,
                    }
                )
                global_index += 1

        if not generated_lines:
            raise ValueError("No reference lines were generated")

        logger.debug(
            f"Generated {len(generated_lines)} transverse reference line(s) "
            f"from {len(records)} longitudinal line(s)"
        )
        return generated_lines

    @staticmethod
    @log_call
    def add_reference_lines_from_longitudinal_line(
        geom_file: Union[str, Path],
        longitudinal_lines: Any,
        storage_area: str,
        spacing: float,
        line_length: float,
        **kwargs: Any,
    ) -> int:
        """
        Generate and insert transverse reference lines into a geometry file.

        This is a convenience wrapper around
        :meth:`generate_reference_lines_from_longitudinal_line` and
        :meth:`add_reference_lines`. Use the generator directly when manual
        review of the proposed coordinates is needed before writing.

        Args:
            geom_file: Path to geometry file (.g##).
            longitudinal_lines: Source line input accepted by
                ``generate_reference_lines_from_longitudinal_line``.
            storage_area: Name of the 2D flow area receiving the reference
                lines.
            spacing: Station interval along each source line.
            line_length: Generated transverse reference-line length.
            **kwargs: Additional generator options such as
                ``longitudinal_line_name``, ``orientation_plan_hdf``, and
                ``name_template``.

        Returns:
            int: Number of reference lines inserted.
        """
        generated_lines = (
            GeomReferenceFeatures.generate_reference_lines_from_longitudinal_line(
                longitudinal_lines,
                spacing,
                line_length,
                storage_area=storage_area,
                **kwargs,
            )
        )
        return GeomReferenceFeatures.add_reference_lines(
            geom_file,
            generated_lines,
            storage_area,
        )

    @staticmethod
    def _sample_velocity_orientation(
        station_points: List[Any],
        *,
        orientation: str,
        orientation_plan_hdf: Optional[Union[str, Path]],
        orientation_time_index: Union[int, str],
        orientation_query_method: str,
        orientation_fallback: str,
        velocity_min: float,
        depth_min: float,
        ras_object: Optional[Any],
    ) -> List[dict]:
        """Sample optional velocity/depth orientation metadata for points."""
        empty_samples = [
            {
                "orientation_angle": None,
                "velocity_x": np.nan,
                "velocity_y": np.nan,
                "velocity": np.nan,
                "depth": np.nan,
                "mesh_name": None,
                "cell_id": None,
                "distance": np.nan,
            }
            for _ in station_points
        ]

        if orientation == "normal":
            return empty_samples

        coords = np.array([_point_xy(point) for point in station_points], dtype=float)
        try:
            from ..hdf.HdfResultsQuery import HdfResultsQuery

            vx_df = HdfResultsQuery.query_points(
                orientation_plan_hdf,
                coords,
                variable="velocity_x",
                time_index=orientation_time_index,
                method=orientation_query_method,
                ras_object=ras_object,
            )
            vy_df = HdfResultsQuery.query_points(
                orientation_plan_hdf,
                coords,
                variable="velocity_y",
                time_index=orientation_time_index,
                method=orientation_query_method,
                ras_object=ras_object,
            )
            depth_df = None
            if orientation == "depth_velocity":
                depth_df = HdfResultsQuery.query_points(
                    orientation_plan_hdf,
                    coords,
                    variable="depth",
                    time_index=orientation_time_index,
                    method=orientation_query_method,
                    ras_object=ras_object,
                )
        except Exception as exc:
            if orientation_fallback == "raise":
                raise
            logger.warning(
                "Velocity-based reference-line orientation unavailable; "
                "falling back to line-normal orientation"
            )
            logger.debug("Velocity orientation fallback reason: %s", exc)
            return empty_samples

        samples = []
        for idx in range(len(station_points)):
            vx = float(vx_df.iloc[idx]["value"])
            vy = float(vy_df.iloc[idx]["value"])
            velocity = float(math.hypot(vx, vy))
            depth = (
                float(depth_df.iloc[idx]["value"])
                if depth_df is not None
                else np.nan
            )

            valid_velocity = np.isfinite(velocity) and velocity >= velocity_min
            valid_depth = (
                orientation != "depth_velocity"
                or (np.isfinite(depth) and depth >= depth_min)
            )
            if valid_velocity and valid_depth:
                orientation_angle = math.degrees(math.atan2(vy, vx)) + 90.0
            else:
                orientation_angle = None

            samples.append(
                {
                    "orientation_angle": orientation_angle,
                    "velocity_x": vx,
                    "velocity_y": vy,
                    "velocity": velocity,
                    "depth": depth,
                    "mesh_name": str(vx_df.iloc[idx]["mesh_name"]),
                    "cell_id": int(vx_df.iloc[idx]["cell_id"]),
                    "distance": float(vx_df.iloc[idx]["distance"]),
                }
            )

        return samples

    @staticmethod
    @log_call
    def add_reference_lines(
        geom_file: Union[str, Path],
        lines: List[dict],
        storage_area: str,
    ) -> int:
        """
        Insert reference lines into a plain text geometry file.

        Reference lines are inserted after BC Lines and before IC Points
        or LCMann sections. They persist through HEC-RAS recomputation
        because HEC-RAS reads them from the plain text file during
        geometry preprocessing.

        Args:
            geom_file: Path to geometry file (.g##)
            lines: List of dicts with:
                - 'name': str -- unique reference line name
                - 'coordinates': list of (x,y) tuples or array (N,2)
            storage_area: Name of the 2D flow area (e.g., 'BaldEagleCr')

        Returns:
            int: Number of reference lines inserted

        Example:
            >>> GeomReferenceFeatures.add_reference_lines(
            ...     "model.g01",
            ...     lines=[
            ...         {"name": "Gauge_01", "coordinates": [(1000, 2000), (1100, 2000)]},
            ...     ],
            ...     storage_area="MyMesh",
            ... )
        """
        geom_file = Path(geom_file)
        if not geom_file.exists():
            raise FileNotFoundError(f"Geometry file not found: {geom_file}")

        if not lines:
            raise ValueError("lines must contain at least one reference line")

        # Read file with CRLF preservation
        with open(geom_file, "r", encoding="utf-8", errors="ignore", newline="") as f:
            file_lines = f.readlines()

        names = {b['name'] for b in _reference_line_blocks(file_lines)}
        # Build reference line blocks
        new_blocks = []
        for item in lines:
            name = _validate_reference_line_field(item["name"], "line name", 40, allow_commas=True)
            storage_area = _validate_reference_line_field(storage_area, "storage_area", 16)
            if name in names:
                raise ValueError(f"Duplicate reference line name {name!r}")
            names.add(name)
            coords = np.asarray(item["coordinates"], dtype=np.float64)
            if coords.ndim != 2 or coords.shape[1] != 2 or len(coords) < 2 or not np.isfinite(coords).all():
                raise ValueError(
                    f"Reference line '{name}' needs at least 2 points as (N,2) array"
                )
            block = _build_reference_line_block(name, storage_area, coords)
            new_blocks.extend(block)

        # Find insertion point: after last BC Line block, before IC Points or LCMann
        insert_idx = len(file_lines)  # default: end of file

        last_bc_line_idx = -1
        first_ic_point_idx = -1
        first_lcmann_idx = -1
        first_existing_refline_idx = -1

        for i, line in enumerate(file_lines):
            stripped = line.rstrip("\r\n")
            if stripped.startswith("BC Line Text Position="):
                last_bc_line_idx = i
            if stripped.startswith(("IC Point Name=", "Reference Point Name=")) and first_ic_point_idx == -1:
                first_ic_point_idx = i
            if stripped.startswith("LCMann ") and first_lcmann_idx == -1:
                first_lcmann_idx = i
            if stripped.startswith("Reference Line Name=") and first_existing_refline_idx == -1:
                first_existing_refline_idx = i

        # Priority: insert at existing ref line location, or after BC lines,
        # or before IC points, or before LCMann
        if first_existing_refline_idx >= 0:
            insert_idx = first_existing_refline_idx
        elif last_bc_line_idx >= 0:
            insert_idx = last_bc_line_idx + 1
        elif first_ic_point_idx >= 0:
            insert_idx = first_ic_point_idx
        elif first_lcmann_idx >= 0:
            insert_idx = first_lcmann_idx

        # Detect line ending from file
        line_ending = "\r\n" if file_lines and "\r\n" in file_lines[0] else "\n"

        # Insert
        insert_lines = [block_line + line_ending for block_line in new_blocks]
        file_lines[insert_idx:insert_idx] = insert_lines

        GeomParser.safe_write_geometry(
            geom_file,
            file_lines,
            create_backup=True,
        )

        logger.debug(
            f"Inserted {len(lines)} reference line(s) into {geom_file.name} "
            f"(storage area: {storage_area}) at line {insert_idx + 1}"
        )
        return len(lines)

    @staticmethod
    @log_call
    def replace_reference_lines(
        geom_file: Union[str, Path],
        storage_area: str,
        reference_lines: Sequence[Mapping[str, Any]],
        *,
        expected_existing_names: Optional[Sequence[str]] = None,
        create_backup: bool = True,
    ) -> Optional[Path]:
        """Atomically replace one 2D area's complete reference-line collection.

        This is the safe mutation for reduced 2D domains: callers can remove
        parent reference lines that no longer intersect the retained mesh and
        optionally clip the survivors before replacing them. Reference lines
        belonging to other 2D areas are preserved byte-for-byte.

        Names may contain commas, parentheses and spaces. Unchanged named
        lines retain their original records, including padding, positions and
        coordinate precision. Changed collections are written with CRLF.
        An unchanged ordered collection is not rewritten, preserving all bytes
        and its placement in the file.

        ``expected_existing_names`` is an optional ordered optimistic-
        concurrency guard. An empty ``reference_lines`` sequence removes all
        reference lines associated with ``storage_area``. Returns the backup
        path when ``create_backup`` is true, otherwise ``None``.
        """
        geom_path = Path(geom_file)
        if not geom_path.is_file():
            raise FileNotFoundError(f"Geometry file not found: {geom_path}")
        area = _validate_reference_line_field(
            storage_area,
            "storage_area",
            _REFERENCE_LINE_STORAGE_AREA_BYTES,
        )

        prepared: List[tuple[str, List[str]]] = []
        seen: set[str] = set()
        for index, item in enumerate(reference_lines):
            if not isinstance(item, Mapping):
                raise TypeError(f"reference_lines[{index}] must be a mapping")
            name = _validate_reference_line_field(
                item.get("name", ""),
                f"reference_lines[{index}] name",
                _REFERENCE_LINE_NAME_BYTES,
                allow_commas=True,
            )
            name_key = name.casefold()
            if name_key in seen:
                raise ValueError(f"duplicate reference line name: {name!r}")
            seen.add(name_key)
            if "coordinates" not in item:
                raise ValueError(
                    f"Reference line {name!r} is missing coordinates"
                )
            coords = np.asarray(item["coordinates"], dtype=np.float64)
            if coords.ndim != 2 or coords.shape[1] != 2 or len(coords) < 2:
                raise ValueError(
                    f"Reference line {name!r} needs at least 2 points as "
                    "an (N, 2) array"
                )
            if not np.isfinite(coords).all():
                raise ValueError(
                    f"Reference line {name!r} coordinates must be finite"
                )
            prepared.append((name, _build_reference_line_block(name, area, coords)))

        with open(
            geom_path,
            "r",
            encoding="utf-8",
            errors="strict",
            newline="",
        ) as handle:
            file_lines = handle.readlines()
        _require_unique_2d_storage_area(file_lines, area)
        blocks = _reference_line_blocks(file_lines)
        original_file_lines = list(file_lines)
        original_blocks = list(blocks)
        target_blocks = [block for block in blocks if block["storage_area"] == area]
        existing_names = [str(block["name"]) for block in target_blocks]
        if expected_existing_names is not None:
            expected_existing = [
                str(name).strip() for name in expected_existing_names
            ]
            if existing_names != expected_existing:
                raise ValueError(
                    f"Reference-line population changed for {area!r}: expected "
                    f"{expected_existing!r}, observed {existing_names!r}"
                )

        line_ending = "\r\n" if any(
            line.endswith("\r\n") for line in file_lines
        ) else "\n"
        replacement_lines: list[str] = []
        unchanged_names: list[str] = []
        for (name, new_block), item in zip(prepared, reference_lines):
            matches = [block for block in target_blocks if block["name"] == name]
            if len(matches) == 1 and np.array_equal(
                matches[0]["coordinates"], item["coordinates"]
            ):
                block = matches[0]
                replacement_lines.extend(
                    original_file_lines[int(block["start"]):int(block["end"])]
                )
                unchanged_names.append(name)
            else:
                replacement_lines.extend(line + line_ending for line in new_block)

        if unchanged_names != existing_names or len(unchanged_names) != len(prepared):
            for block in sorted(target_blocks, key=lambda value: value["start"], reverse=True):
                del file_lines[int(block["start"]):int(block["end"])]
            insert_idx = _reference_line_insert_index(file_lines)
            file_lines[insert_idx:insert_idx] = replacement_lines

        written_blocks = _reference_line_blocks(file_lines)
        written_names = [
            str(block["name"])
            for block in written_blocks
            if block["storage_area"] == area
        ]
        expected_names = [name for name, _ in prepared]
        if written_names != expected_names:
            raise RuntimeError(
                f"Reference-line replacement validation failed: {written_names!r}"
            )

        original_other_blocks = [
            (
                block["name"],
                block["storage_area"],
                "".join(
                    original_file_lines[int(block["start"]):int(block["end"])]
                ),
            )
            for block in original_blocks
            if block["storage_area"] != area
        ]
        written_other_blocks = [
            (
                block["name"],
                block["storage_area"],
                "".join(file_lines[int(block["start"]):int(block["end"])]),
            )
            for block in written_blocks
            if block["storage_area"] != area
        ]
        if written_other_blocks != original_other_blocks:
            raise RuntimeError("Reference-line replacement changed another 2D area's data")

        if file_lines == original_file_lines:
            backup_path = GeomParser.create_backup(geom_path) if create_backup else None
        else:
            backup_path = GeomParser.safe_write_geometry(
                geom_path,
                file_lines,
                create_backup=create_backup,
            )
        logger.info(
            "Replaced %d reference line(s) with %d for %s in %s",
            len(existing_names),
            len(expected_names),
            area,
            geom_path.name,
        )
        return backup_path

    @staticmethod
    @log_call
    def add_reference_points(
        geom_file: Union[str, Path],
        points: List[dict],
    ) -> int:
        """Append native Reference Point Name/Position records to geometry.

        points contains unique name (at most 40 UTF-8 bytes), finite x and y in
        project coordinates. Names are preserved without a prefix. Native records
        are placed before LCMann, after existing reference features. An existing
        .bak is preserved; validation completes before writing. Returns the number
        inserted. Duplicate names, invalid fields or coordinates raise ValueError.

        Before this fix the method wrote IC Point records. Existing IC Points are
        preserved and are not converted or returned as native reference points.
        To migrate, explicitly supply desired names/coordinates to this method.
        Mesh membership and solver-recorded output require preprocessing and a new
        computation; a text round trip alone does not establish output validity.
        """
        geom_file = Path(geom_file)
        if not geom_file.exists():
            raise FileNotFoundError(f"Geometry file not found: {geom_file}")
        if not points:
            raise ValueError("points must contain at least one reference point")
        with open(geom_file, "r", encoding="utf-8", newline="") as f:
            file_lines = f.readlines()
        names = {p["name"] for p in _reference_point_records(file_lines)}
        blocks = []
        for item in points:
            name = _validate_reference_line_field(item['name'], "point name", 40, allow_commas=True)
            if name in names:
                raise ValueError(f"Duplicate native reference point name {name!r}")
            names.add(name)
            x, y = float(item['x']), float(item['y'])
            if not math.isfinite(x) or not math.isfinite(y):
                raise ValueError(f"Reference point {name!r} needs finite X,Y")
            blocks.extend(_build_reference_point_block(name, x, y))
        insert = next((i for i, line in enumerate(file_lines) if line.startswith("LCMann ")), len(file_lines))
        ending = "\r\n" if file_lines and file_lines[0].endswith("\r\n") else "\n"
        file_lines[insert:insert] = [line + ending for line in blocks]
        GeomParser.safe_write_geometry(geom_file, file_lines, create_backup=True)
        return len(points)

    @staticmethod
    @log_call
    def replace_reference_points(
        geom_file: Union[str, Path],
        points: Sequence[Mapping[str, Any]],
        *,
        expected_existing_names: Optional[Sequence[str]] = None,
        create_backup: bool = True,
    ) -> Optional[Path]:
        """Replace the complete native reference-point collection atomically.

        Pass an empty collection to remove all native reference points. To remove
        selected points, filter ``get_reference_points()`` and pass the survivors.
        IC Point records and all unrelated bytes and line endings are preserved.
        Unchanged named points retain their original formatting. Callers must
        exclude concurrent writers. This edits geometry text only; preprocess
        and validate mesh membership before accepting subsequent solver results.

        Args:
            geom_file: Geometry text file, as str or Path.
            points: Ordered mappings with unique name, finite x and finite y.
                Names follow the same 40-byte contract as add_reference_points.
            expected_existing_names: Optional exact ordered population guard.
            create_backup: Preserve a numbered backup before replacement.

        Returns:
            Optional[Path]: Retained backup path, or None when backups are disabled.

        Raises:
            ValueError: Invalid points, malformed native records or failed guard.
            TypeError: A point is not a mapping or create_backup is not boolean.
            RuntimeError: Source bytes changed while preparing the replacement.
            OSError: Reading, backup creation or atomic replacement failed.
        """
        import io
        import os
        import shutil
        import tempfile

        path = Path(geom_file)
        if not isinstance(create_backup, bool):
            raise TypeError('create_backup must be a bool')
        original = path.read_bytes()
        # Preserve unrelated legacy bytes without changing native name encoding.
        lines = io.StringIO(original.decode('utf-8', errors='surrogateescape'), newline='').readlines()
        records = _reference_point_records(lines)
        starts = [i for i, line in enumerate(lines) if line.startswith('Reference Point Name=')]
        positions = {i + 1 for i in starts}
        if any(line.startswith('Reference Point Position=') and i not in positions
               for i, line in enumerate(lines)):
            raise ValueError('Orphan native Reference Point Position record')
        names = [record['name'] for record in records]
        if expected_existing_names is not None and list(expected_existing_names) != names:
            raise ValueError(f'Reference-point population changed: observed {names!r}')
        prepared, seen = [], set()
        for index, item in enumerate(points):
            if not isinstance(item, Mapping):
                raise TypeError(f'points[{index}] must be a mapping')
            name = _validate_reference_line_field(item.get('name', ''), 'point name', 40, allow_commas=True)
            if name in seen:
                raise ValueError(f'Duplicate native reference point name {name!r}')
            seen.add(name)
            try:
                x, y = float(item['x']), float(item['y'])
            except (KeyError, TypeError, ValueError) as exc:
                raise ValueError(f'Reference point {name!r} requires numeric X,Y') from exc
            if not math.isfinite(x) or not math.isfinite(y):
                raise ValueError(f'Reference point {name!r} needs finite X,Y')
            prepared.append(dict(name=name, x=x, y=y))
        if prepared == records:
            return GeomParser.create_backup(path) if create_backup else None
        ending = next((e for line in lines for e in ('\r\n', '\n', '\r')
                       if line.endswith(e)), '\n')
        retained = {r['name']: (r, lines[i:i+2]) for r, i in zip(records, starts)}
        replacement = []
        for point in prepared:
            if replacement and not replacement[-1].endswith(('\r', '\n')):
                replacement[-1] += ending
            old = retained.get(point['name'])
            block = old[1] if old and old[0] == point else [
                line + ending for line in _build_reference_point_block(**point)]
            replacement.extend(block)
        removed = set(starts) | positions
        insert = starts[0] if starts else next(
            (i for i, line in enumerate(lines) if line.startswith('LCMann ')), len(lines))
        if replacement and insert and not lines[insert-1].endswith(('\r', '\n')):
            # Adding a separator would alter an unrelated unterminated record.
            raise ValueError('Cannot insert points after an unterminated unrelated record')
        updated = [line for i, line in enumerate(lines[:insert]) if i not in removed]
        suffix = [line for i, line in enumerate(lines[insert:], insert) if i not in removed]
        if suffix and replacement and not replacement[-1].endswith(('\r', '\n')):
            replacement[-1] += ending
        updated.extend(replacement)
        updated.extend(suffix)
        if _reference_point_records(updated) != prepared:
            raise RuntimeError('Reference-point replacement validation failed')
        output = ''.join(updated).encode('utf-8', errors='surrogateescape')
        fd, temporary = tempfile.mkstemp(prefix=path.name + '.', suffix='.tmp', dir=path.parent)
        temporary = Path(temporary)
        try:
            with os.fdopen(fd, 'wb') as stream:
                stream.write(output)
            shutil.copymode(path, temporary)
            if path.read_bytes() != original:
                raise RuntimeError('Geometry changed during reference-point replacement')
            backup = GeomParser.create_backup(path) if create_backup else None
            if path.read_bytes() != original:
                raise RuntimeError('Geometry changed during reference-point backup')
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)
        logger.info('Replaced %d native reference points with %d in %s', len(records), len(prepared), path.name)
        return backup

    @staticmethod
    @log_call
    def get_reference_lines(geom_file: Union[str, Path]) -> List[dict]:
        """Read named area-associated lines; reject malformed coordinate blocks."""
        geom_file = Path(geom_file)
        encoding = "utf-8"
        try:
            with geom_file.open(encoding=encoding, newline="") as f:
                lines = f.readlines()
        except UnicodeDecodeError:
            encoding = "cp1252"
            with geom_file.open(encoding=encoding, newline="") as f:
                lines = f.readlines()
        blocks = _reference_line_blocks(lines, encoding=encoding)
        return [dict(name=b['name'], storage_area=b['storage_area'], coordinates=b['coordinates']) for b in blocks]

    @staticmethod
    @log_call
    def get_reference_line_connectivity(geom_hdf: Union[str, Path]) -> dict:
        """Report the reference-line connectivity tables in a geometry HDF.

        HEC-RAS 7.0.x opens ``Geometry/Reference Lines/Internal Faces``
        before the first unsteady time step. A HEC-RAS 7.0.1 or 7.0.2 plan
        computation that imports new or changed 2D reference lines can write
        ``Internal Cells`` without ``Internal Faces`` (observed for projects
        on a mapped network drive), and the solver then stops in
        ``READ_UN_HDF_REF_PROF2``.

        Args:
            geom_hdf: Geometry HDF (``.g##.hdf``) to inspect. It is opened
                read-only.

        Returns:
            dict: ``file_version``, ``line_count``, ``two_d_line_names``,
            ``has_internal_cells``, ``has_internal_faces``,
            ``lines_with_faces`` and ``needs_native_completion`` (True when
            2D reference lines exist and ``Internal Faces`` is absent).
        """
        from ._reference_line_connectivity import reference_line_connectivity

        return reference_line_connectivity(geom_hdf)

    @staticmethod
    @log_call
    def complete_reference_line_connectivity(
        geom_hdf: Union[str, Path],
        ras_object=None,
        ras_version: Optional[str] = None,
        timeout: int = 1800,
    ) -> dict:
        """Ask HEC-RAS to write missing reference-line face connectivity.

        When :meth:`get_reference_line_connectivity` reports
        ``needs_native_completion``, this runs HEC-RAS's own geometry
        completion (:meth:`RasProcess.compute_geometry`, ``RasProcess.exe
        CompleteGeometry``) on the geometry HDF in place and reads the file
        again. ras-commander writes no connectivity table itself. A later
        plan computation keeps the completed table, so the plan runs.

        ``RasCmdr.compute_plan`` applies this automatically after a native
        run fails in ``READ_UN_HDF_REF_PROF2``. Call it directly to prepare
        a geometry before a run, or to repair a geometry HDF written by an
        earlier HEC-RAS 7.0.x computation.

        Args:
            geom_hdf: Geometry HDF (``.g##.hdf``), modified in place. Use a
                project copy when the original must stay unchanged.
            ras_object: Project whose HEC-RAS version and ``.rasmap`` select
                the RasProcess executable and spatial reference.
            ras_version: Optional HEC-RAS version override, for example
                ``"7.0.2"``.
            timeout: Native completion time limit in seconds.

        Returns:
            dict: JSON-safe report with ``attempted``, ``success``,
            ``native_success``, ``native_error`` and the ``before`` and
            ``after`` connectivity reports. ``success`` is True when no
            completion was needed, or when HEC-RAS wrote ``Internal Faces``.
        """
        from ._reference_line_connectivity import complete_reference_line_connectivity

        return complete_reference_line_connectivity(
            geom_hdf, ras_object=ras_object, ras_version=ras_version, timeout=timeout
        )

    @staticmethod
    @log_call
    def get_reference_points(geom_file: Union[str, Path]) -> List[dict]:
        """Read native Reference Point records as name/x/y dictionaries.

        IC Point records are separate initial-condition features and are ignored,
        even when their names start with 'Reference Point'. No inferred conversion
        occurs. Malformed native records or duplicate names raise ValueError.
        """
        with open(Path(geom_file), "r", encoding="utf-8", newline="") as f:
            return _reference_point_records(f.readlines())
