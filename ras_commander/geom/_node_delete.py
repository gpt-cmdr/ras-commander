"""Shared deletion of 1D river-node structure blocks (bridges, inline structures).

The public entry points are :meth:`GeomBridge.delete_bridges` and
:meth:`GeomInlineWeir.delete_inline_structures`. Both follow
:meth:`GeomLateral.delete_lateral_structures`: the block extent is proven by
record grammar before anything is written, every external reference is
collected first, and the geometry write is rechecked before plan files change.
Description text is never read as records.
"""

from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple, Union

from .._ras_text import _normalize_ras_newlines, _replace_ras_bytes
from ..LoggingConfig import get_logger
from .GeomParser import GeomParser

logger = get_logger(__name__)

_STATION_KEY = "Type RM Length L Ch R"
_STATION_PREFIX = f"{_STATION_KEY} ="
# Node, storage area and connection descriptions, and the file's own description.
_DESCRIPTION_MARKERS = ("DESCRIPTION", "GEOM DESCRIPTION")
# Plan, unsteady flow file and boundary condition descriptions.
_MODEL_DESCRIPTION_BEGINS = (
    "BEGIN DESCRIPTION", "BEGIN FILE DESCRIPTION", "BEGIN BOUNDARY DESCRIPTION",
)


def visible_records(lines: List[str], source: Union[str, Path]) -> List[str]:
    """Return ``lines`` with description text replaced by blank lines.

    Everything from ``BEGIN DESCRIPTION`` through ``END DESCRIPTION``, or from
    ``BEGIN GEOM DESCRIPTION`` through ``END GEOM DESCRIPTION`` (the geometry
    file's own description), is free text: a line such as ``River Reach=...``
    inside it must neither locate nor end a block. Line indices are kept, so
    ranges found in the result apply to ``lines``. A description that is not
    closed by its own end marker before the next description or the end of the
    file raises ``ValueError``, because the text's extent is unknown.
    """
    label = Path(source).name
    visible = list(lines)
    begin, marker = None, ""
    for index, line in enumerate(lines):
        opened = next((m for m in _DESCRIPTION_MARKERS if line.startswith(f"BEGIN {m}")), None)
        if begin is None:
            if opened is None:
                continue
            begin, marker = index, opened
        elif opened is not None:
            raise ValueError(
                f"{label} line {begin + 1}: BEGIN {marker} has no END {marker} before "
                f"line {index + 1}; refusing to locate records"
            )
        elif line.startswith(f"END {marker}"):
            begin = None
        visible[index] = "\n"
    if begin is not None:
        raise ValueError(
            f"{label} line {begin + 1}: BEGIN {marker} has no END {marker}; "
            "refusing to locate records"
        )
    return visible


def visible_model_texts(texts: List[str], source: Union[str, Path]) -> List[str]:
    """Return plan or unsteady flow lines with description text replaced by ``""``.

    HEC-RAS writes free text between ``BEGIN DESCRIPTION:`` and
    ``END DESCRIPTION:`` in plans, and between the ``FILE DESCRIPTION`` and
    ``BOUNDARY DESCRIPTION`` markers in unsteady flow files. Only a whole-line
    marker opens or closes a description. Line indices are kept. A description
    without its own end marker raises ``ValueError``.
    """
    label = Path(source).name
    visible = list(texts)
    begin, marker = None, ""
    for index, text in enumerate(texts):
        word = text.strip().rstrip(":").rstrip().upper()
        if begin is None:
            if word not in _MODEL_DESCRIPTION_BEGINS:
                continue
            begin, marker = index, word[len("BEGIN "):]
        elif word == f"BEGIN {marker}":
            break
        elif word == f"END {marker}":
            begin = None
        visible[index] = ""
    if begin is not None:
        raise ValueError(
            f"{label} line {begin + 1}: BEGIN {marker} has no END {marker}; "
            "refusing to read its records"
        )
    return visible


def write_geometry_exactly(
    path: Path, lines: List[str], *, create_backup: bool = True
) -> Optional[Path]:
    """Write ``lines`` atomically and prove the whole file equals them.

    The file is written with :meth:`GeomParser.safe_write_geometry`, which
    ends every line with CRLF. Unless the result equals ``lines`` with CRLF
    endings byte for byte, the original bytes are put back and ``IOError``
    is raised. Returns the backup path, or None without ``create_backup``.
    """
    expected = _normalize_ras_newlines("".join(lines)).encode("utf-8", "surrogateescape")
    original = path.read_bytes()
    backup = GeomParser.safe_write_geometry(
        path, lines, create_backup=create_backup, errors="surrogateescape"
    )
    if path.read_bytes() != expected:
        _replace_ras_bytes(path, original)
        raise IOError(
            f"Written {path.name} differs from the expected content; restored the original"
        )
    return backup


def _validate_node_block(
    block: List[str],
    station: str,
    label: str,
    record_prefixes: Tuple[str, ...],
    table_header_prefix: Optional[str],
) -> None:
    """Raise unless every line after a node header is grammar of that node type.

    The block extent comes from a terminator list. An unrecognized record
    means the list missed a top-level record, so nothing is deleted.
    """
    in_description = False
    in_table = False
    for line in block:
        text = line.rstrip("\r\n")
        if in_description:
            in_description = not text.startswith("END DESCRIPTION")
            continue
        if text.startswith("BEGIN DESCRIPTION"):
            in_description = True
            continue
        if not text.strip() or text[:1] in " -.0123456789":
            continue  # blank separator or fixed-width / comma data row
        if table_header_prefix and text.startswith(table_header_prefix):
            in_table = True
            continue
        if text.startswith(record_prefixes):
            in_table = False
            continue
        if in_table and "," in text and "=" not in text:
            continue  # named row under its table header (for example a gate)
        raise ValueError(
            f"{label} station {station} is followed by unrecognized record "
            f"{text[:60]!r}; refusing to infer the block extent"
        )
    if in_description:
        raise ValueError(f"{label} station {station} has an unterminated description")


def find_node_blocks(
    lines: List[str],
    river: str,
    reach: str,
    requested: set,
    *,
    type_code: str,
    label: str,
    required_prefix: str,
    record_prefixes: Tuple[str, ...],
    table_header_prefix: Optional[str] = None,
) -> Dict[str, Tuple[int, int]]:
    """Locate validated node blocks of one type for requested stations in one reach.

    Pass ``lines`` through :func:`visible_records` first, so description text
    can neither switch the current reach nor end a block.
    """
    from .GeomLateral import GeomLateral

    reach_terminators = GeomLateral.LATERAL_BLOCK_TERMINATORS
    block_terminators = (*reach_terminators, "Reach XS=", _STATION_PREFIX)
    found: Dict[str, Tuple[int, int]] = {}
    within_reach = False
    for index, line in enumerate(lines):
        location = GeomParser.extract_river_reach(line)
        if location is not None:
            within_reach = location == (river, reach)
        elif line.startswith(reach_terminators):
            within_reach = False
        elif within_reach and line.startswith(_STATION_PREFIX):
            fields = GeomParser.extract_comma_list(line, _STATION_KEY)
            if len(fields) < 2 or fields[1] not in requested:
                continue
            station = fields[1]
            if fields[0] != type_code or station in found:
                raise ValueError(f"Expected one Type {type_code} {label} at station {station}")
            end = next(
                (i for i in range(index + 1, len(lines)) if lines[i].startswith(block_terminators)),
                len(lines),
            )
            if not any(record.startswith(required_prefix) for record in lines[index + 1:end]):
                raise ValueError(f"Missing {label} records at station {station}")
            _validate_node_block(
                lines[index + 1:end], station, label, record_prefixes, table_header_prefix
            )
            found[station] = index, end
    return found


def _location_matches(text: str, river: str, reach: str, requested: set) -> bool:
    """Return True when a keyed line names ``river, reach`` and a requested station.

    The station is field 3. ``Boundary Location`` also carries a range end in
    field 4 (uniform lateral inflow); other records keep values there.
    """
    key, separator, payload = text.partition("=")
    if not separator:
        return False
    parts = [part.strip() for part in payload.split(",")]
    stations = parts[2:4] if key == "Boundary Location" else parts[2:3]
    return parts[:2] == [river, reach] and bool(requested.intersection(stations))


def delete_reach_nodes(
    geom_file,
    river: str,
    reach: str,
    stations: Sequence[str],
    *,
    type_code: str,
    label: str,
    required_prefix: str,
    record_prefixes: Tuple[str, ...],
    table_header_prefix: Optional[str] = None,
    remove_plan_breaches: bool = False,
) -> Path:
    """Delete validated node blocks and, optionally, plan breach blocks at them.

    Returns the geometry backup path. Raises ``ValueError`` before any write
    when a station is absent or ambiguous, a block is malformed, a description
    is unterminated, or a plan or unsteady flow file bound to this geometry
    still names a removed station (other than plan breach blocks, when
    ``remove_plan_breaches`` is set). The geometry is rewritten with CRLF line
    endings and must equal the expected lines exactly; plan files keep every
    byte outside the removed breach blocks.
    """
    from .GeomLateral import GeomLateral
    from ..RasBreach import RasBreach

    if isinstance(stations, str) or not stations or any(
        not isinstance(station, str) or not station.strip() for station in stations
    ):
        raise ValueError(f"Supply nonempty {label} station identifiers as a sequence of strings")
    requested = set(stations)
    if len(requested) != len(stations):
        raise ValueError(f"Supply unique {label} station identifiers")

    finder = dict(
        type_code=type_code, label=label, required_prefix=required_prefix,
        record_prefixes=record_prefixes, table_header_prefix=table_header_prefix,
    )
    path = Path(geom_file)
    with path.open(encoding="utf-8", errors="surrogateescape") as stream:
        lines = stream.readlines()
    found = find_node_blocks(visible_records(lines, path), river, reach, requested, **finder)
    if missing := requested.difference(found):
        raise ValueError(f"{label} station(s) absent in {river}/{reach}: {sorted(missing)}")

    # Collect every external reference before writing anything.
    plans = GeomLateral._plans_for_geometry(path)
    references = []
    for unsteady in sorted({u for _, u in plans if u is not None and u.is_file()}):
        for number, text in enumerate(GeomLateral._read_model_lines(unsteady)[1], 1):
            if _location_matches(text, river, reach, requested):
                references.append(f"{unsteady.name} line {number}: {text.split('=', 1)[0]}")
    plan_edits = []
    for plan_path, _ in plans:
        raw_lines, texts = GeomLateral._read_model_lines(plan_path)
        spans = [
            (block.start_index, block.end_index)
            for block in RasBreach._parse_breach_blocks(texts)
            if (block.location.river, block.location.reach) == (river, reach)
            and block.location.station in requested
        ]
        covered = {i for start, end in spans for i in range(start, end)}
        for number, text in enumerate(texts, 1):
            if number - 1 in covered and remove_plan_breaches:
                continue
            if _location_matches(text, river, reach, requested):
                references.append(f"{plan_path.name} line {number}: {text.split('=', 1)[0]}")
        if spans and remove_plan_breaches:
            for start, end in sorted(spans, reverse=True):
                del raw_lines[start:end]
            plan_edits.append((plan_path, b"".join(raw_lines), len(spans)))
    if references:
        raise ValueError(
            f"Plan or unsteady flow records reference {label} station(s) {sorted(requested)} "
            f"in {river}/{reach}: {'; '.join(references)}. Remove them before deleting "
            f"the {label} blocks."
        )

    for start, end in sorted(found.values(), reverse=True):
        del lines[start:end]
    backup = write_geometry_exactly(path, lines)

    with path.open(encoding="utf-8", errors="surrogateescape") as stream:
        written_lines = visible_records(stream.readlines(), path)
    remaining = find_node_blocks(written_lines, river, reach, requested, **finder)
    if remaining:
        GeomParser.rollback_geometry(path, backup)
        raise IOError(f"Geometry write did not remove {label} station(s) {sorted(remaining)}")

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
