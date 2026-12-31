"""The geometry-preprocessing completion contract matches native structure products.

HEC-RAS writes one ``Geometry/Structures/Attributes`` row per structure,
including lateral structures, which in the plain-text geometry are
``Type RM Length L Ch R = 6`` sections with no other marker line. HEC-RAS
7.0.2 builds ``Geometry/Structures/Property Tables`` for bridges and culverts
only; inline, lateral and connection structures have none.

The contract used to miss lateral structures (Dam Breaching g03: 10 expected,
19 native rows) and to require property tables for any structure, so an
inline-structure-only geometry could never complete.

Both examples ship a native ``.g##.hdf`` whose ``Structures/Attributes`` rows
are HEC-RAS's own.
"""

from __future__ import annotations

from pathlib import Path

import h5py
import pytest

from ras_commander import RasExamples
from ras_commander.geom._preprocess_contract import snapshot, validate


def _geometry(project_name: str, number: str, tmp_path: Path) -> tuple[Path, Path]:
    project = Path(RasExamples.extract_project(project_name, output_path=tmp_path))
    text = next(project.glob(f"*.g{number}"))
    return text, text.with_name(text.name + ".hdf")


def _native_rows(hdf: Path) -> int:
    with h5py.File(hdf, "r") as f:
        return int(f["Geometry/Structures/Attributes"].shape[0])


def test_lateral_structures_are_counted_like_hec_ras(tmp_path):
    text, hdf = _geometry("Dam Breaching", "03", tmp_path)
    lines = text.read_text(encoding="utf-8", errors="replace").splitlines()
    laterals = sum(
        line.startswith("Type RM Length L Ch R =") and line.split("=", 1)[1].split(",")[0].strip() == "6"
        for line in lines
    )
    assert laterals == 9

    expected = snapshot(text, hdf, require_complete_products=False)

    assert expected["features"]["Geometry/Structures"] == _native_rows(hdf) == 19
    assert expected["bridge_culverts"] == 7
    _, missing, _ = validate(text, hdf, expected, 0)
    assert not any("Structures/Attributes: invalid shape" in issue for issue in missing)


def test_inline_only_geometry_does_not_require_property_tables(tmp_path):
    text, hdf = _geometry("NavigationDam", "02", tmp_path)
    expected = snapshot(text, hdf, require_complete_products=False)
    assert expected["bridge_culverts"] == 0
    assert expected["features"]["Geometry/Structures"] == _native_rows(hdf) == 2

    _, missing, _ = validate(text, hdf, expected, 0)

    assert "Geometry/Structures/Property Tables" not in missing
    assert not any("Structures/Attributes" in issue for issue in missing)


def test_bridges_still_require_property_tables(tmp_path):
    text, hdf = _geometry("Dam Breaching", "03", tmp_path)
    expected = snapshot(text, hdf, require_complete_products=False)
    with h5py.File(hdf, "r") as f:
        assert "Property Tables" not in f["Geometry/Structures"]

    _, missing, _ = validate(text, hdf, expected, 0)

    assert "Geometry/Structures/Property Tables" in missing
