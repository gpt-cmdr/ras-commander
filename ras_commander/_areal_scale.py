"""Check that planar area in a CRS is true ground area where the data lie.

Planar area times the CRS unit squared is ground area only where the projection
preserves area. Albers is exact, and State Plane and UTM zones are within 1% inside
their areas of use, but Web Mercator (EPSG:3857) overstates area 2.2 times in Seattle.
The projection name does not settle the question: a Mercator whose latitude of true
scale is at the site is accurate there, and a State Plane zone far outside its state is
not. So the ratio is measured.

The rule: at nine points of the extent (corners, edge midpoints and center), planar area
divided by true area on the CRS's own ellipsoid must be finite and within 2% of 1. Inside
its area of use the ratio is off by at most 0.65% for a State Plane zone (Alaska zone 1)
and 0.2% for a UTM zone.
"""

import math
from typing import Any, Iterable, List, Sequence, Tuple

from ._optional_deps import require_module

AREAL_SCALE_TOLERANCE = 0.02

# Half-width of the central differences. From 1 m to 1 km the ratio changes by about 1e-8.
_STEP_METRES = 100.0


def extent_points(bounds: Sequence[float]) -> List[Tuple[float, float]]:
    """Corners, edge midpoints and center of ``(left, bottom, right, top)``."""
    left, bottom, right, top = (float(value) for value in bounds)
    return [
        (x, y)
        for y in (bottom, (bottom + top) / 2, top)
        for x in (left, (left + right) / 2, right)
    ]


def feet_per_unit(metres_per_unit: float) -> float:
    """Feet per CRS unit. International and US survey feet both count as one foot,
    so an acre is 43,560 square feet of either."""
    if math.isclose(metres_per_unit, 0.3048, rel_tol=1e-5):
        return 1.0
    return metres_per_unit / 0.3048


def horizontal_crs(crs: Any, label: str = "CRS") -> Any:
    """Return the horizontal part of ``crs`` as a ``pyproj.CRS``.

    Args:
        crs: Anything ``pyproj.CRS.from_user_input`` accepts, or ``None``.
        label: How the error names the CRS, for example ``"Raster CRS"``.

    Raises:
        ValueError: The CRS is missing or cannot be read.
        OptionalDependencyError: pyproj is not installed.
    """
    if crs is None:
        raise ValueError(f"{label} is missing. Area needs a projected CRS.")
    require_module("pyproj", "Checking the area of a map projection")
    from pyproj import CRS
    from pyproj.exceptions import CRSError

    try:
        system = CRS.from_user_input(crs)
    except CRSError as exc:
        raise ValueError(f"{label} cannot be read: {exc}") from exc
    while system.is_bound or system.is_compound:
        system = system.source_crs if system.is_bound else system.sub_crs_list[0]
    return system


def require_area_true(
    crs: Any, points: Iterable[Tuple[float, float]], label: str = "CRS"
) -> float:
    """Return meters per unit of ``crs`` if planar area is ground area at ``points``.

    Args:
        crs: As for :func:`horizontal_crs`.
        points: Coordinates in ``crs``, from :func:`extent_points`.
        label: As for :func:`horizontal_crs`.

    Raises:
        ValueError: The CRS is missing, unreadable, not projected or without a linear
            unit, or planar area differs from ground area by more than 2%.
    """
    import numpy as np

    system = horizontal_crs(crs, label)
    if not system.is_projected:
        raise ValueError(
            f"{label} '{system.name}' is not projected ({system.type_name}). "
            "Area needs a projected CRS."
        )
    unit = system.axis_info[0].unit_conversion_factor if system.axis_info else 0.0
    if not (math.isfinite(unit) and unit > 0):
        raise ValueError(f"{label} '{system.name}' has no known linear unit.")

    scale = _areal_scale(system, unit, points)
    if not np.isfinite(scale).all():
        raise ValueError(
            f"{label} '{system.name}' is not defined over this extent, so its areas "
            "cannot be checked. Check that the CRS belongs to these coordinates."
        )
    low, high = float(scale.min()), float(scale.max())
    if max(abs(low - 1), abs(high - 1)) > AREAL_SCALE_TOLERANCE:
        raise ValueError(
            f"{label} '{system.name}' does not preserve area here: planar area is "
            f"{low:.4g} to {high:.4g} times ground area (limit: within "
            f"{AREAL_SCALE_TOLERANCE:.0%} of 1). Use a State Plane, UTM or equal-area CRS."
        )
    return float(unit)


def _areal_scale(system, unit, points):
    """Planar area over true ellipsoidal area at each point of a projected CRS.

    The ground area of a small CRS square is the cross product of the derivatives of its
    earth-centered position, so poles, the antimeridian and prime meridians need no
    special case. Points outside the projection's domain give NaN or infinity.
    """
    import numpy as np
    from pyproj import CRS, Transformer

    a, b = system.ellipsoid.semi_major_metre, system.ellipsoid.semi_minor_metre
    eccentricity2 = 1 - (b / a) ** 2
    # A geographic CRS on the same ellipsoid: always in degrees, and no datum shift.
    geographic = CRS.from_dict({"proj": "longlat", "a": a, "b": b})
    inverse = Transformer.from_crs(system, geographic, always_xy=True)
    x, y = np.array(list(points), dtype=float).T
    step = _STEP_METRES / unit

    def position(east, north):
        lon, lat = np.radians(inverse.transform(east, north))
        normal = a / np.sqrt(1 - eccentricity2 * np.sin(lat) ** 2)
        return np.array([
            normal * np.cos(lat) * np.cos(lon),
            normal * np.cos(lat) * np.sin(lon),
            normal * (1 - eccentricity2) * np.sin(lat),
        ])

    with np.errstate(all="ignore"):
        d_east = (position(x + step, y) - position(x - step, y)) / (2 * step)
        d_north = (position(x, y + step) - position(x, y - step)) / (2 * step)
        ground = np.linalg.norm(np.cross(d_east.T, d_north.T), axis=1)
        return unit ** 2 / ground
