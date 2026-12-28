"""Shared parsing, formatting, and monotonicity screening for HEC-RAS Flow Roughness Factors.

Supports both:
- 1D plan-level ``Roughness Change=`` blocks in ``.p##`` files
  (``River, Reach, Upstream RS, Downstream RS, N``).
- 2D Calibration Region ``Roughness Change=`` + ``Roughness Change Calib Region=``
  blocks in ``.g##`` geometry files.

Monotonicity screening implements the exact piecewise-linear elasticity criterion
(``f_j + s * Q_j >= 0``, equivalently ``Z_j = Q_j + f_j / |s| >= 2 * Q_j`` and
``epsilon(Q_j^-) >= -1``) using exact rational arithmetic so boundary segments
are classified without binary floating-point drift.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from fractions import Fraction
import math
from typing import Any, Dict, List, Optional, Set, Tuple

import pandas as pd

from ._fixed_width import _format_fixed_width_value
from .LoggingConfig import get_logger

logger = get_logger(__name__)

# HEC-RAS 2D User's Manual & empirical 6.6/7.0.2 cutoff: Flow Roughness Factor
# curves apply only where base Manning's n <= 0.09 (skipped at 0.091 even while
# the HDF Flow Roughness Factor output continues reporting the curve value).
FLOW_ROUGHNESS_2D_MAX_BASE_N = 0.09

_FLOW_COLUMNS = ("Flow", "flow", "Q", "q", "Discharge", "discharge")
_FACTOR_COLUMNS = (
    "Roughness Factor",
    "roughness_factor",
    "Factor",
    "factor",
    "n_factor",
    "f",
)

SCREEN_COLUMNS = [
    "Segment Index",
    "Q_start",
    "f_start",
    "Q_end",
    "f_end",
    "Slope",
    "Zero Crossing",
    "Min Safe Zero Crossing",
    "End Elasticity",
    "Criterion",
    "Monotone",
    "Status",
]


def _coerce_finite_float(value: Any, label: str) -> float:
    if isinstance(value, (bool, str, bytes)):
        raise ValueError(f"{label} must be a finite real number, got {value!r}")
    try:
        num = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{label} must be a finite real number, got {value!r}") from exc
    if not math.isfinite(num):
        raise ValueError(f"{label} must be finite, got {value!r}")
    return num


def _first_matching_column(df: pd.DataFrame, candidates: Tuple[str, ...]) -> Optional[str]:
    lower_map = {str(col).strip().lower(): col for col in df.columns}
    for name in candidates:
        if name in df.columns:
            return name
        found = lower_map.get(name.lower())
        if found is not None:
            return found
    return None


def coerce_flow_roughness_table(table: Any) -> List[Tuple[float, float]]:
    """Coerce and validate a Flow Roughness Factor table into ``[(Q, factor), ...]``.

    Accepts:
    - ``pd.DataFrame`` with Flow/Roughness Factor columns (or any 2-column DataFrame),
    - ``Mapping[float, float]`` mapping flow to factor, or
    - ``Sequence[Tuple[float, float]]`` of ``(flow, factor)`` pairs.

    Raises:
        ValueError: If empty, non-numeric, non-finite, negative flow,
            non-strictly-increasing flow, or non-positive roughness factor.
    """
    raw_pairs: List[Tuple[Any, Any]] = []

    if isinstance(table, pd.DataFrame):
        if table.empty:
            raise ValueError("Flow roughness factor table cannot be empty.")
        flow_col = _first_matching_column(table, _FLOW_COLUMNS)
        factor_col = _first_matching_column(table, _FACTOR_COLUMNS)
        if flow_col is not None and factor_col is not None:
            for q_val, f_val in zip(table[flow_col].tolist(), table[factor_col].tolist()):
                raw_pairs.append((q_val, f_val))
        elif len(table.columns) == 2:
            for q_val, f_val in zip(table.iloc[:, 0].tolist(), table.iloc[:, 1].tolist()):
                raw_pairs.append((q_val, f_val))
        else:
            raise ValueError(
                "Flow roughness factor DataFrame must contain Flow and Roughness Factor "
                f"columns (or exactly 2 columns); got {list(table.columns)!r}."
            )
    elif isinstance(table, Mapping):
        if not table:
            raise ValueError("Flow roughness factor table cannot be empty.")
        raw_pairs = list(table.items())
    elif isinstance(table, Sequence) and not isinstance(table, (str, bytes)):
        if not table:
            raise ValueError("Flow roughness factor table cannot be empty.")
        for idx, item in enumerate(table):
            if not isinstance(item, Sequence) or isinstance(item, (str, bytes)) or len(item) != 2:
                raise ValueError(
                    f"Row {idx} of flow roughness factor table must be a 2-tuple (flow, factor); "
                    f"got {item!r}."
                )
            raw_pairs.append((item[0], item[1]))
    else:
        raise ValueError(
            "table must be a DataFrame, mapping of {flow: factor}, or sequence of (flow, factor) pairs."
        )

    pairs: List[Tuple[float, float]] = []
    prev_q: Optional[float] = None
    for idx, (q_raw, f_raw) in enumerate(raw_pairs):
        q = _coerce_finite_float(q_raw, f"Flow at row {idx}")
        f = _coerce_finite_float(f_raw, f"Roughness factor at row {idx}")
        if q < 0.0:
            raise ValueError(f"Flow at row {idx} must be >= 0, got {q!r}.")
        if f <= 0.0:
            raise ValueError(f"Roughness factor at row {idx} must be > 0, got {f!r}.")
        if prev_q is not None and q <= prev_q:
            raise ValueError(
                f"Flow values must be strictly increasing (row {idx}: {q!r} <= {prev_q!r})."
            )
        prev_q = q
        pairs.append((q, f))

    return pairs


def _format_field(value: float) -> str:
    """Format one flow or factor as the 8-character field HEC-RAS stores."""
    return _format_fixed_width_value(
        value,
        width=8,
        max_decimals=6,
        min_decimals=0,
        trim_trailing_zeros=True,
    )


def stored_flow_roughness_pairs(table: Any) -> List[Tuple[float, float]]:
    """Validate ``table`` and return the pairs HEC-RAS will read back.

    Rounding to 8-character fields can merge neighbouring flows, turn a small
    factor into zero, or move a segment across the monotonicity limit. Writers
    must therefore validate and screen these values, not the input values.

    Raises:
        ValueError: If the table is invalid as given or after rounding, or if a
            value does not fit an 8-character field.
    """
    pairs = coerce_flow_roughness_table(table)
    stored = [(float(_format_field(q)), float(_format_field(f))) for q, f in pairs]
    try:
        return coerce_flow_roughness_table(stored)
    except ValueError as exc:
        raise ValueError(
            "Flow roughness factor table is not valid after rounding to the "
            f"8-character fields HEC-RAS stores: {exc}"
        ) from exc


def screen_flow_roughness_table(table: Any) -> pd.DataFrame:
    """Screen a Flow Roughness Factor table for rating-curve fold risk.

    For each piecewise-linear segment ``(Q_i, f_i) -> (Q_j, f_j)`` with negative
    slope ``s = (f_j - f_i) / (Q_j - Q_i) < 0``, the steady Manning balance
    ``G(Q) = Q * f(Q)`` is strictly increasing on ``[Q_i, Q_j]`` if and only if:

    - ``f_j + s * Q_j >= 0`` (equivalently ``f_i - s * Q_i + 2 * s * Q_j >= 0``),
    - zero-crossing ``Z_j = Q_j + f_j / |s| >= 2 * Q_j``, and
    - left-limit elasticity ``epsilon(Q_j^-) = s * Q_j / f_j >= -1``.

    Segments with ``s >= 0`` (flat or rising) are unconditionally monotone.
    Boundary decisions use exact rational arithmetic via ``fractions.Fraction``
    so equality cases (e.g. ``[(0, 2), (1, 1)]``) are classified cleanly as
    ``"MARGINAL"`` (``Monotone=True``).

    Args:
        table: DataFrame, mapping ``{flow: factor}``, or sequence of ``(flow, factor)`` pairs.

    Returns:
        pd.DataFrame with one row per segment and ``df.attrs["is_monotone"]`` /
        ``df.attrs["violating_segments"]`` summary attributes.
    """
    pairs = coerce_flow_roughness_table(table)
    rows: List[Dict[str, Any]] = []

    for seg_idx in range(len(pairs) - 1):
        qi_f, fi_f = pairs[seg_idx]
        qj_f, fj_f = pairs[seg_idx + 1]

        qi = Fraction(str(qi_f))
        fi = Fraction(str(fi_f))
        qj = Fraction(str(qj_f))
        fj = Fraction(str(fj_f))

        slope = (fj - fi) / (qj - qi)
        criterion = fj + slope * qj
        end_elasticity = (slope * qj) / fj
        min_safe_z = 2 * qj

        if slope >= 0:
            zero_crossing = math.inf
            monotone = True
            status = "PASS"
        else:
            zero_crossing = float(qj + fj / (-slope))
            if criterion > 0:
                monotone = True
                status = "PASS"
            elif criterion == 0:
                monotone = True
                status = "MARGINAL"
            else:
                monotone = False
                status = "VIOLATES"

        rows.append(
            {
                "Segment Index": seg_idx,
                "Q_start": qi_f,
                "f_start": fi_f,
                "Q_end": qj_f,
                "f_end": fj_f,
                "Slope": float(slope),
                "Zero Crossing": zero_crossing,
                "Min Safe Zero Crossing": float(min_safe_z),
                "End Elasticity": float(end_elasticity),
                "Criterion": float(criterion),
                "Monotone": monotone,
                "Status": status,
            }
        )

    df = pd.DataFrame(rows, columns=SCREEN_COLUMNS)
    violating = int((~df["Monotone"]).sum()) if not df.empty else 0
    df.attrs["is_monotone"] = violating == 0
    df.attrs["violating_segments"] = violating
    return df


def warn_or_raise_non_monotone(
    table: Any,
    *,
    context: str,
    screen: bool = True,
    allow_non_monotone: bool = True,
) -> Optional[pd.DataFrame]:
    """Run monotonicity screening and emit a plain-language warning or ValueError."""
    if not screen and allow_non_monotone:
        return None
    screen_df = screen_flow_roughness_table(table)
    bad = screen_df[~screen_df["Monotone"]]
    if bad.empty:
        return screen_df

    seg_notes = [
        (
            f"segment {int(row['Segment Index'])} "
            f"(Q={row['Q_start']:g}->{row['Q_end']:g}, "
            f"f={row['f_start']:g}->{row['f_end']:g}: "
            f"Z_j={row['Zero Crossing']:.4g} < 2*Q_end={row['Min Safe Zero Crossing']:.4g}, "
            f"elasticity={row['End Elasticity']:.4g} < -1)"
        )
        for _, row in bad.iterrows()
    ]
    message = (
        f"Flow roughness factor table for {context} violates the rating-curve "
        f"monotonicity criterion (Z_j >= 2*Q_end / elasticity >= -1) on "
        f"{len(bad)} segment(s): {'; '.join(seg_notes)}. "
        "Steeply falling factor curves can cause folded rating curves, rising/falling "
        "hysteresis, multiple steady states, or constant-inflow oscillations in HEC-RAS."
    )
    if not allow_non_monotone:
        raise ValueError(message)
    logger.warning(message)
    return screen_df


def _parse_fixed_width_8(line: str) -> List[float]:
    """Parse 8-character fixed-width numeric fields from a Roughness Change data line."""
    raw = line.rstrip("\r\n")
    values: List[float] = []
    for pos in range(0, len(raw), 8):
        token = raw[pos : pos + 8].strip()
        if not token:
            continue
        values.append(float(token))
    return values


def format_roughness_change_block(
    *,
    pairs: Sequence[Tuple[float, float]],
    river: str = "",
    reach: str = "",
    upstream_rs: str = "",
    downstream_rs: str = "",
    region_name: Optional[str] = None,
    newline: str = "\r\n",
) -> List[str]:
    """Format a 1D or 2D ``Roughness Change=`` block in HEC-RAS fixed-width syntax."""
    n = len(pairs)
    if region_name is not None:
        header = f"Roughness Change={'':<16},{'':<16},{'':<8},{'':<8}, {n} {newline}"
    else:
        header = (
            f"Roughness Change={str(river).strip():<16},"
            f"{str(reach).strip():<16},"
            f"{str(upstream_rs).strip():<8},"
            f"{str(downstream_rs).strip():<8}, {n} {newline}"
        )

    data_lines: List[str] = []
    chunk: List[str] = []
    for q_val, f_val in pairs:
        chunk.append(_format_field(q_val) + _format_field(f_val))
        if len(chunk) == 5:
            data_lines.append("".join(chunk) + newline)
            chunk = []
    if chunk:
        data_lines.append("".join(chunk) + newline)

    out = [header, *data_lines]
    if region_name is not None:
        out.append(f"Roughness Change Calib Region={str(region_name).strip()}{newline}")
    return out


def upsert_roughness_change_block(
    lines: Sequence[str],
    matching: Sequence[Mapping[str, Any]],
    new_block: Sequence[str],
    *,
    insert_idx: int,
    newline: str,
) -> List[str]:
    """Return ``lines`` with ``new_block`` replacing ``matching`` or inserted.

    The first matching block is replaced and later duplicates are removed. With
    no match, the block goes in at ``insert_idx``. A missing final newline is
    added only when the block is inserted directly after that line.
    """
    out = list(lines)
    if matching:
        first = matching[0]
        for extra in reversed(matching[1:]):
            del out[extra["start_idx"] : extra["end_idx"]]
        out[first["start_idx"] : first["end_idx"]] = new_block
        return out

    if insert_idx > 0 and not out[insert_idx - 1].endswith(("\n", "\r")):
        out[insert_idx - 1] += newline
    out[insert_idx:insert_idx] = new_block
    return out


def description_line_indices(lines: Sequence[str]) -> Set[int]:
    """Return the indices of lines in ``BEGIN``/``END DESCRIPTION`` blocks.

    A ``BEGIN DESCRIPTION`` with no ``END DESCRIPTION`` before the next one is
    not a block, so an unterminated description cannot hide model records.
    """
    indices: Set[int] = set()
    begin: Optional[int] = None
    for idx, line in enumerate(lines):
        marker = line.strip().upper()
        if marker.startswith("BEGIN DESCRIPTION"):
            begin = idx
            if "END DESCRIPTION" in marker:
                indices.add(idx)
                begin = None
        elif begin is not None and marker.startswith("END DESCRIPTION"):
            indices.update(range(begin, idx + 1))
            begin = None
    return indices


def parse_roughness_change_blocks(lines: Sequence[str]) -> List[Dict[str, Any]]:
    """Parse all ``Roughness Change=`` blocks from a plan or geometry text file.

    Text inside ``BEGIN DESCRIPTION`` ... ``END DESCRIPTION`` is ignored.

    Returns a list of block dicts with keys:
    - ``kind``: ``"2d_region"`` or ``"1d_reach"``
    - ``start_idx``, ``end_idx``: half-open line indices ``[start_idx, end_idx)``
    - ``river``, ``reach``, ``upstream_rs``, ``downstream_rs`` (strings, stripped)
    - ``region_name``: calibration region name for ``"2d_region"`` blocks, else ``None``
    - ``pairs``: ``List[Tuple[float, float]]``
    """
    blocks: List[Dict[str, Any]] = []
    description = description_line_indices(lines)
    i = 0
    total = len(lines)

    while i < total:
        line = lines[i]
        if i in description or not line.startswith("Roughness Change="):
            i += 1
            continue

        raw_header = line.split("=", 1)[1].rstrip("\r\n")
        parts = raw_header.split(",")
        if len(parts) < 5:
            logger.warning("Skipping malformed Roughness Change header at line %d: %r", i + 1, line)
            i += 1
            continue

        river = parts[0].strip()
        reach = parts[1].strip()
        upstream_rs = parts[2].strip()
        downstream_rs = parts[3].strip()
        try:
            count = int(parts[4].strip())
        except ValueError:
            logger.warning("Skipping non-integer Roughness Change count at line %d: %r", i + 1, line)
            i += 1
            continue

        expected_values = max(0, count) * 2
        values: List[float] = []
        j = i + 1
        while j < total and len(values) < expected_values:
            candidate = lines[j]
            if "=" in candidate or not candidate.strip():
                break
            try:
                values.extend(_parse_fixed_width_8(candidate))
            except ValueError:
                break
            j += 1

        pairs: List[Tuple[float, float]] = [
            (values[k], values[k + 1]) for k in range(0, min(len(values), expected_values) - 1, 2)
        ]

        region_name: Optional[str] = None
        kind = "1d_reach"
        if j < total and lines[j].startswith("Roughness Change Calib Region="):
            region_name = lines[j].split("=", 1)[1].strip()
            kind = "2d_region"
            j += 1

        blocks.append(
            {
                "kind": kind,
                "start_idx": i,
                "end_idx": j,
                "river": river,
                "reach": reach,
                "upstream_rs": upstream_rs,
                "downstream_rs": downstream_rs,
                "region_name": region_name,
                "pairs": pairs,
            }
        )
        i = j

    return blocks
