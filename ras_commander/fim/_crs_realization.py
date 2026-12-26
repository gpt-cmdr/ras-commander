"""Explicit, recorded use of terrain whose CRS differs only in NAD83 realization.

Two projected CRSs can share the projection method, every parameter, the axes
and the units, and still name different realizations of NAD83 (for example
EPSG:2278 and EPSG:6588). HEC-RAS uses such terrain coordinates as stored. This
module classifies a pair from its definitions and describes a caller-approved
relabel. It never transforms coordinates and never applies itself by default.
"""

import re
from dataclasses import dataclass
from typing import Any

from .errors import FimUnsupportedError

REFUSE = "refuse"
USE_MODEL_CRS = "use_model_crs"
POLICIES = (REFUSE, USE_MODEL_CRS)
OPTION = f'crs_datum_realization="{USE_MODEL_CRS}"'
SCHEMA = "ras-commander-crs-relabel/1"

# Realizations of the United States NAD83 datum, as EPSG and ESRI name them
# after normalizing case and punctuation. Locally adjusted ESRI variants
# ("... HARN Adj MN ...") and NAD83(CSRS) are not in this family.
_NAD83 = re.compile(
    r"(?:d )?(?:north american (?:datum )?1983|nad ?83|nad 1983)"
    r"(?: (?:harn|hpgn|high accuracy reference network|high precision geodetic network"
    r"|fbn|federal base network"
    r"|cors96|continuously operating reference station 1996"
    r"|nsrs2007|2007|national spatial reference system 2007"
    r"|2011|national spatial reference system 2011"
    r"|pa11|national spatial reference system pa11"
    r"|ma11|national spatial reference system ma11))?"
)


def validate_policy(value):
    if value not in POLICIES:
        raise ValueError(f"crs_datum_realization must be one of {POLICIES}")
    return value


def _is_nad83(datum):
    name = re.sub(r"[^a-z0-9]+", " ", str(datum.name).lower()).strip()
    return _NAD83.fullmatch(name) is not None


def compare_crs(first, second):
    """Classify two CRSs as ``(kind, reason)``.

    ``kind`` is ``equivalent``, ``datum_realization`` or ``different``.
    ``datum_realization`` requires projected CRSs with the same projection
    method, parameters, axis order and units, the same ellipsoid and prime
    meridian, equal vertical components when present, and two datums of the
    NAD83 family. PROJ compares the definitions; no EPSG code is consulted.
    """
    from pyproj import CRS

    from ._source_crs import source_crs

    a, b = source_crs(first), source_crs(second)
    if a == b:
        return "equivalent", "definitions are equivalent"
    if a.is_compound or b.is_compound:
        if not (a.is_compound and b.is_compound):
            return "different", "only one CRS defines a vertical component"
        a, *a_vertical = a.sub_crs_list
        b, *b_vertical = b.sub_crs_list
        if a_vertical != b_vertical:
            return "different", "vertical datums or units differ"
    if a.type_name != "Projected CRS" or b.type_name != "Projected CRS":
        return "different", "both CRSs must be projected"
    datums = a.geodetic_crs.datum, b.geodetic_crs.datum
    if None in datums or not all(_is_nad83(datum) for datum in datums):
        return "different", "datums are not both NAD83 realizations"
    if a.ellipsoid != b.ellipsoid or a.prime_meridian != b.prime_meridian:
        return "different", "ellipsoids or prime meridians differ"
    # Put both projections on one geodetic base: what remains to compare is the
    # method, its parameters, and the axes with their order and units.
    definition = a.to_json_dict()
    definition["base_crs"] = b.to_json_dict()["base_crs"]
    definition.pop("id", None)
    if CRS.from_json_dict(definition) != b:
        return "different", "projection method, parameters, axes or units differ"
    return "datum_realization", f"datums differ only in NAD83 realization ({datums[0].name}; {datums[1].name})"


@dataclass(frozen=True)
class CrsRelabel:
    """An approved relabel: coordinates stay as stored, products carry the model CRS."""

    terrain_crs: Any
    model_crs: Any
    model_definition: str
    record: dict

    @property
    def name(self):
        return self.record["crs_used"]

    def aoi_grid_crs(self, constraint):
        """CRS for an AOI; one given in the terrain CRS is also used as stored."""
        if constraint is not None and constraint.crs == self.terrain_crs:
            return self.terrain_crs
        return self.model_crs


def _model_definition(hdf):
    """Return ``(definition, resolved)`` for the model without its terrain's label.

    ``HdfBase.get_projection`` gives no CRS when the terrain layers of the
    project disagree with its own projection. The plan HDF and RAS Mapper
    projection then still define the model, provided that every terrain layer
    differs from them at most in NAD83 realization.
    """
    from ..hdf.HdfBase import HdfBase
    from ..hdf.HdfUtils import HdfUtils

    definition = HdfBase.get_projection(hdf)
    if definition is not None:
        return definition, True
    evidence = HdfUtils.collect_hdf_crs_evidence(hdf)
    own = HdfUtils.resolve_crs_evidence([e for e in evidence if e.source != "terrain_hdf"])
    if own.status != "resolved":
        raise FimUnsupportedError("model has no valid projected CRS")
    for item in evidence:
        if item.source == "terrain_hdf" and item.status == "found":
            kind, reason = compare_crs(item.wkt, own.crs)
            if kind == "different":
                raise FimUnsupportedError(
                    f"model has no valid projected CRS; a project terrain layer conflicts with it ({reason})")
    return own.to_crs_string(), False


def admit(hdf, terrain_crs, policy=REFUSE):
    """Check a terrain CRS against its model; return ``None`` or an approved relabel.

    ``None`` means the definitions are equivalent. Every other pair is refused
    unless it differs only in NAD83 realization and ``policy`` opts in.
    """
    from pyproj.exceptions import CRSError

    from ..hdf.HdfUtils import HdfUtils
    from ._source_crs import describe_crs, source_crs

    validate_policy(policy)
    try:
        definition, resolved = _model_definition(hdf)
        model_crs = source_crs(definition)
        kind, reason = compare_crs(terrain_crs, model_crs)
    except (CRSError, ValueError, TypeError) as exc:
        raise FimUnsupportedError("model has no valid projected CRS") from exc
    if kind == "equivalent" and resolved:
        return None
    if kind == "equivalent":
        kind, reason = "datum_realization", (
            "terrain layers differ from the model CRS only in NAD83 realization")
    if kind == "different":
        raise FimUnsupportedError(f"model and terrain CRS differ; no relabelling or reprojection ({reason})")
    if policy != USE_MODEL_CRS:
        raise FimUnsupportedError(
            f"model and terrain CRS differ; no relabelling or reprojection by default. Project {reason}. "
            f"Pass {OPTION} to use the stored coordinates unchanged under the model CRS")
    terrain = source_crs(terrain_crs)
    epsg = HdfUtils.get_equivalent_epsg(model_crs)
    return CrsRelabel(terrain, model_crs, definition, {
        "schema": SCHEMA, "option": {"crs_datum_realization": policy},
        "reason": reason,
        "terrain_crs": describe_crs(terrain_crs), "model_crs": describe_crs(definition),
        "crs_used": f"EPSG:{epsg}" if epsg is not None else model_crs.to_wkt(),
        "coordinates_transformed": False,
        "statement": "Coordinates are used as stored, with no datum transformation or reprojection."})
