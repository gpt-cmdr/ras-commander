"""
Vertical-datum guard for USGS gauge elevations.

USGS gauge altitudes and stage-derived water-surface elevations are published
against a named vertical datum (for example NGVD29 or NAVD88). HEC-RAS models
carry elevations in whatever datum their terrain used. Comparing the two
without reconciling them silently biases every stage metric by the datum shift,
which varies by location and can exceed a foot.

This module never guesses that shift. It either confirms that two datum codes
are the same, or applies an offset that the caller supplied explicitly, and
otherwise raises :class:`VerticalDatumError` ("fail closed").

Conversion between NGVD29 and NAVD88 is deliberately *not* implemented here:
it is location dependent and belongs to dedicated tools (for example NOAA/NGS
VERTCON or VDatum). Compute the offset there and pass it as ``datum_offset``.

Offset convention
-----------------
``datum_offset`` is the amount added to an elevation in ``from_datum`` to obtain
the elevation in ``to_datum``::

    elevation_to = elevation_from + datum_offset
"""

import math
import numbers
import re
from typing import Any, Dict, Optional, Union

import numpy as np
import pandas as pd

from ..Decorators import log_call
from ..LoggingConfig import get_logger

logger = get_logger(__name__)


class VerticalDatumError(ValueError):
    """Raised when vertical datums cannot be reconciled without guessing."""


# Compacted (upper-case, no spaces/hyphens/underscores) spellings -> canonical code.
_KNOWN_DATUMS: Dict[str, str] = {
    "NAVD88": "NAVD88",
    "NAVD1988": "NAVD88",
    "NORTHAMERICANVERTICALDATUMOF1988": "NAVD88",
    "NGVD29": "NGVD29",
    "NGVD1929": "NGVD29",
    "NATIONALGEODETICVERTICALDATUMOF1929": "NGVD29",
    "SEALEVELDATUMOF1929": "NGVD29",
}

# Metres per unit.
_LENGTH_UNITS_M: Dict[str, float] = {
    "ft": 0.3048, "feet": 0.3048, "foot": 0.3048,
    "m": 1.0, "meter": 1.0, "meters": 1.0, "metre": 1.0, "metres": 1.0,
}


def _unit_factor(units: Any) -> float:
    key = str(units).strip().lower() if units is not None else ""
    if key not in _LENGTH_UNITS_M:
        raise ValueError(
            f"Unsupported length units {units!r}; use one of 'ft' or 'm'."
        )
    return _LENGTH_UNITS_M[key]


class UsgsVerticalDatum:
    """Static helpers that keep gauge and model elevations on one vertical datum."""

    @staticmethod
    def normalize_code(code: Any) -> Optional[str]:
        """
        Return a canonical vertical-datum code, or ``None`` when none is recorded.

        Recognised NAVD88 / NGVD29 spellings (codes and long names, any case,
        spaces or hyphens) are mapped to ``"NAVD88"`` / ``"NGVD29"``. Any other
        non-empty value is returned upper-cased with whitespace collapsed, so it
        is *not* treated as equal to a different datum and never guessed at.
        """
        if code is None:
            return None
        try:
            if pd.isna(code):
                return None
        except (TypeError, ValueError):
            pass
        text = " ".join(str(code).split())
        if not text:
            return None
        compact = re.sub(r"[\s_\-]", "", text).upper()
        return _KNOWN_DATUMS.get(compact, text.upper())

    @staticmethod
    def check(gauge_datum: Any, model_datum: Any) -> Dict[str, Any]:
        """
        Report whether two datum codes agree, without raising.

        Returns
        -------
        dict
            ``status`` (``"match"``, ``"mismatch"`` or ``"unknown"``),
            ``gauge_datum`` and ``model_datum`` (normalised, may be ``None``),
            and ``requires_offset`` (True unless the status is ``"match"``).
        """
        gauge = UsgsVerticalDatum.normalize_code(gauge_datum)
        model = UsgsVerticalDatum.normalize_code(model_datum)
        if gauge is None or model is None:
            status = "unknown"
        elif gauge == model:
            status = "match"
        else:
            status = "mismatch"
        return {
            "status": status,
            "gauge_datum": gauge,
            "model_datum": model,
            "requires_offset": status != "match",
        }

    @staticmethod
    def _validated_offset(datum_offset: Any) -> Optional[float]:
        if datum_offset is None:
            return None
        if (
            isinstance(datum_offset, bool)
            or not isinstance(datum_offset, numbers.Real)
            or not math.isfinite(float(datum_offset))
        ):
            raise VerticalDatumError(
                f"datum_offset must be a finite number, got {datum_offset!r}."
            )
        return float(datum_offset)

    @staticmethod
    @log_call
    def resolve_offset(
        from_datum: Any,
        to_datum: Any,
        datum_offset: Optional[float] = None,
        *,
        assume_same_datum: bool = False,
    ) -> float:
        """
        Return the offset to apply (``to = from + offset``), or raise.

        The returned offset is in the same units as ``datum_offset`` (0.0 when
        the datums match or ``assume_same_datum`` is acknowledged).

        Raises
        ------
        VerticalDatumError
            When the datums differ (or either is unknown) and no explicit
            ``datum_offset`` was supplied; when ``datum_offset`` is not a finite
            number; or when a non-zero offset is supplied for identical datums.
        """
        offset = UsgsVerticalDatum._validated_offset(datum_offset)
        info = UsgsVerticalDatum.check(from_datum, to_datum)
        source, target = info["gauge_datum"], info["model_datum"]

        if info["status"] == "match":
            if offset not in (None, 0.0):
                raise VerticalDatumError(
                    f"Both elevations are already on {source}; a non-zero "
                    f"datum_offset ({offset}) between identical datums is "
                    "ambiguous. Remove datum_offset or correct the datum codes."
                )
            return 0.0

        if offset is not None:
            return offset

        if info["status"] == "unknown":
            if assume_same_datum:
                logger.warning(
                    "Vertical datum unknown (from=%r, to=%r); proceeding because "
                    "assume_same_datum=True. Elevations are assumed to share a datum.",
                    source, target,
                )
                return 0.0
            raise VerticalDatumError(
                f"Vertical datum is unknown or not recorded (from={source!r}, "
                f"to={target!r}). Supply datum_offset explicitly, or pass "
                "assume_same_datum=True after confirming both share a datum."
            )

        raise VerticalDatumError(
            f"Vertical datums differ ({source} -> {target}) and no datum_offset "
            "was supplied. The NGVD29/NAVD88 shift varies by location; compute it "
            "with a datum-conversion tool (e.g. NGS VERTCON or VDatum) and pass "
            "it as datum_offset (to = from + offset)."
        )

    @staticmethod
    @log_call
    def convert_elevation(
        values: Union[float, int, list, np.ndarray, pd.Series],
        *,
        from_datum: Any,
        to_datum: Any,
        datum_offset: Optional[float] = None,
        datum_offset_units: str = "ft",
        from_units: str = "ft",
        to_units: str = "ft",
        assume_same_datum: bool = False,
    ):
        """
        Move elevations between vertical datums and/or length units, fail-closed.

        Parameters
        ----------
        values : scalar, list, ndarray or Series
            Elevations in ``from_datum`` and ``from_units``. A Series keeps its
            index and name; the input is never modified.
        from_datum, to_datum : str or None
            Datum codes or names (``None`` when unknown).
        datum_offset : float, optional
            Explicit shift with ``to = from + datum_offset`` (see module notes).
        datum_offset_units : {'ft', 'm'}, default 'ft'
            Units of ``datum_offset``.
        from_units, to_units : {'ft', 'm'}, default 'ft'
            Units of the input and output elevations.
        assume_same_datum : bool, default False
            Acknowledge that an *unknown* datum is the same as the other side.
            Never overrides a known mismatch.

        Returns
        -------
        float, ndarray or Series
            Converted elevations in ``to_datum`` and ``to_units``.

        Raises
        ------
        VerticalDatumError
            See :meth:`resolve_offset`.
        ValueError
            For unsupported length units.
        """
        scale = _unit_factor(from_units) / _unit_factor(to_units)
        offset_factor = _unit_factor(datum_offset_units) / _unit_factor(to_units)
        offset = UsgsVerticalDatum.resolve_offset(
            from_datum, to_datum, datum_offset, assume_same_datum=assume_same_datum
        )
        shift = offset * offset_factor

        if isinstance(values, pd.Series):
            return values.astype(float) * scale + shift
        if isinstance(values, (numbers.Real, np.floating, np.integer)) and not isinstance(values, bool):
            return float(values) * scale + shift
        return np.asarray(values, dtype=float) * scale + shift
