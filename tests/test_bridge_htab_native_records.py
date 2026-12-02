"""Structure HTab authoring writes the records HEC-RAS 7.0.2 reads.

HEC-RAS keeps two separate things in a bridge's HTab records:

* the curve-point counts of the HTab dialog, ``BC HTab FreeFlow Pts=``,
  ``BC HTab Sub Flow Curves=`` and ``BC HTab Sub Flow Pts=``;
* user-entered rating curves, switched by ``BC Use User HTab Curves=`` and
  sized by ``BC User HTab FreeFlow(D)=`` / ``BC User HTab Sub Curve(D)=``.

Earlier releases wrote ``BC Use User HTab Curves= -1`` by default and stored
the counts in the user-curve records (plus a non-native
``BC User HTab Pts/SubCrv(D)=``). HEC-RAS 7.0.2 rejects such a plan: "user
defined internal boundary curves are selected but there are less than 2
points in the freeflow curve".

Uses the real Bridge Hydraulics example (beaver.g01, bridge at RS 5.4), whose
native block is ``BC HTab HWMax=225``, ``BC HTab TWMax=220``,
``BC HTab MaxFlow=50000``, ``BC Use User HTab Curves=0``,
``BC User HTab FreeFlow(D)= 0``.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from ras_commander import RasExamples
from ras_commander.geom import GeomBridge

LOCATION = ("Beaver Creek", "Kentwood", "5.4")


@pytest.fixture(scope="module")
def bridge_project(tmp_path_factory) -> Path:
    root = tmp_path_factory.mktemp("bridge_htab")
    return Path(RasExamples.extract_project("Bridge Hydraulics", output_path=root))


@pytest.fixture
def geom_file(bridge_project, tmp_path) -> Path:
    target = tmp_path / "beaver.g01"
    shutil.copy2(bridge_project / "beaver.g01", target)
    return target


def _htab_block(geom_file: Path) -> list[str]:
    lines = geom_file.read_text(encoding="utf-8").splitlines()
    structure = GeomBridge._find_structure([line + "\n" for line in lines], *LOCATION)
    end = GeomBridge._find_structure_end([line + "\n" for line in lines], structure["marker_idx"])
    return [
        line for line in lines[structure["marker_idx"]:end]
        if line.startswith(("BC HTab ", "BC Use User HTab", "BC User HTab"))
    ]


def test_native_block_is_the_documented_starting_point(geom_file):
    assert _htab_block(geom_file) == [
        "BC HTab HWMax=225",
        "BC HTab TWMax=220",
        "BC HTab MaxFlow=50000",
        "BC Use User HTab Curves=0",
        "BC User HTab FreeFlow(D)= 0 ",
    ]


def test_default_does_not_enable_user_curves(geom_file):
    GeomBridge.set_htab(geom_file, *LOCATION, max_flow=60000.0, validate=False)

    assert _htab_block(geom_file) == [
        "BC HTab HWMax=225",
        "BC HTab TWMax=220",
        "BC HTab MaxFlow=60000",
        "BC Use User HTab Curves=0",
        "BC User HTab FreeFlow(D)= 0 ",
    ]


def test_curve_counts_use_native_records_in_native_order(geom_file):
    result = GeomBridge.set_htab(
        geom_file, *LOCATION,
        free_flow_points=100, submerged_curves=60, points_per_curve=50,
        validate=False,
    )

    assert _htab_block(geom_file) == [
        "BC HTab FreeFlow Pts= 100 ",
        "BC HTab Sub Flow Curves= 60 ",
        "BC HTab Sub Flow Pts= 50 ",
        "BC HTab HWMax=225",
        "BC HTab TWMax=220",
        "BC HTab MaxFlow=50000",
        "BC Use User HTab Curves=0",
        "BC User HTab FreeFlow(D)= 0 ",
    ]
    assert result["use_user_curves"] is None
    htab = GeomBridge.get_htab_dict(geom_file, *LOCATION, include_invert=False)
    assert (htab["free_flow_points"], htab["submerged_curves"], htab["points_per_curve"]) == (100, 60, 50)
    assert (htab["use_user_curves"], htab["user_free_flow_points"]) == (0, 0)


def test_enabling_user_curves_without_a_curve_is_refused(geom_file):
    original = geom_file.read_bytes()

    with pytest.raises(ValueError, match="user-entered rating curves"):
        GeomBridge.set_htab(geom_file, *LOCATION, use_user_curves=-1, validate=False)

    assert geom_file.read_bytes() == original


def test_legacy_block_is_migrated_to_native_records(geom_file):
    lines = geom_file.read_text(encoding="utf-8").splitlines(keepends=True)
    structure = GeomBridge._find_structure(lines, *LOCATION)
    end = GeomBridge._find_structure_end(lines, structure["marker_idx"])
    first = next(
        i for i in range(structure["marker_idx"], end) if lines[i].startswith("BC HTab HWMax=")
    )
    last = next(
        i for i in range(end - 1, first, -1) if lines[i].startswith("BC User HTab FreeFlow(D)=")
    )
    # The block earlier releases wrote with set_htab(..., free_flow_points=100, ...).
    lines[first:last + 1] = [
        "BC HTab HWMax=  225.0\n",
        "BC HTab TWMax=  220.0\n",
        "BC HTab MaxFlow= 50000.0\n",
        "BC Use User HTab Curves= -1\n",
        "BC User HTab FreeFlow(D)= 100\n",
        "BC User HTab Sub Curve(D)= 60\n",
        "BC User HTab Pts/SubCrv(D)= 50\n",
    ]
    geom_file.write_text("".join(lines), encoding="utf-8")

    result = GeomBridge.set_htab(geom_file, *LOCATION, hw_max=230.0, validate=False)

    assert result["migrated_legacy_records"] is True
    assert _htab_block(geom_file) == [
        "BC HTab FreeFlow Pts= 100 ",
        "BC HTab Sub Flow Curves= 60 ",
        "BC HTab Sub Flow Pts= 50 ",
        "BC HTab HWMax=230",
        "BC HTab TWMax=  220.0",
        "BC HTab MaxFlow= 50000.0",
        "BC Use User HTab Curves=0",
        "BC User HTab FreeFlow(D)= 0 ",
    ]


def _replace_user_block(geom_file: Path, block: list[str]) -> None:
    lines = geom_file.read_text(encoding="utf-8").splitlines(keepends=True)
    structure = GeomBridge._find_structure(lines, *LOCATION)
    end = GeomBridge._find_structure_end(lines, structure["marker_idx"])
    first = next(
        i for i in range(structure["marker_idx"], end)
        if lines[i].startswith("BC Use User HTab Curves=")
    )
    last = next(
        i for i in range(end - 1, first - 1, -1) if lines[i].startswith("BC User HTab FreeFlow(D)=")
    )
    lines[first:last + 1] = block
    geom_file.write_text("".join(lines), encoding="utf-8")


def test_count_only_legacy_block_is_migrated(geom_file):
    # CodeRabbit #922: the partial layout (flag -1 and a FreeFlow(D) count,
    # no Pts/SubCrv(D)) skipped migration, so HEC-RAS still rejected it.
    _replace_user_block(geom_file, [
        "BC Use User HTab Curves= -1\n",
        "BC User HTab FreeFlow(D)= 100\n",
    ])

    result = GeomBridge.set_htab(geom_file, *LOCATION, max_flow=60000.0, validate=False)

    assert result["migrated_legacy_records"] is True
    assert _htab_block(geom_file) == [
        "BC HTab FreeFlow Pts= 100 ",
        "BC HTab HWMax=225",
        "BC HTab TWMax=220",
        "BC HTab MaxFlow=60000",
        "BC Use User HTab Curves=0",
        "BC User HTab FreeFlow(D)= 0 ",
    ]


def test_genuine_user_curve_is_not_migrated(geom_file):
    curve = [
        "BC Use User HTab Curves= -1\n",
        "BC User HTab FreeFlow(D)= 3 \n",
        "     200   50000     210   55000     220   60000\n",
    ]
    _replace_user_block(geom_file, curve)

    result = GeomBridge.set_htab(geom_file, *LOCATION, max_flow=60000.0, validate=False)

    assert result["migrated_legacy_records"] is False
    text = geom_file.read_text(encoding="utf-8")
    assert "".join(curve) in text
    assert "BC HTab FreeFlow Pts=" not in text


def test_native_block_is_not_migrated(geom_file):
    result = GeomBridge.set_htab(geom_file, *LOCATION, max_flow=60000.0, validate=False)
    assert result["migrated_legacy_records"] is False


THREE_POINT_CURVE = [
    "BC Use User HTab Curves= -1\n",
    "BC User HTab FreeFlow(D)= 3 \n",
    "     200   50000     210   55000     220   60000\n",
]


def test_flag_only_update_validates_with_existing_limits(geom_file):
    # CodeRabbit #922: validation saw hw_max/max_flow as missing when only the
    # flag was supplied, although the geometry has both. CodeRabbit #924: the
    # test must start from another flag value so it proves the flag changed.
    _replace_user_block(geom_file, THREE_POINT_CURVE)
    before = _htab_block(geom_file)
    assert "BC HTab HWMax=225" in before and "BC HTab MaxFlow=50000" in before
    assert "BC Use User HTab Curves= -1" in before

    result = GeomBridge.set_htab(geom_file, *LOCATION, use_user_curves=0)

    assert result["use_user_curves"] == 0
    assert _htab_block(geom_file) == [
        "BC HTab HWMax=225",
        "BC HTab TWMax=220",
        "BC HTab MaxFlow=50000",
        "BC Use User HTab Curves=0",
        "BC User HTab FreeFlow(D)= 3 ",
    ]
    # The user-entered curve itself is kept; only the switch changed.
    assert "".join(THREE_POINT_CURVE[1:]) in geom_file.read_text(encoding="utf-8")


def test_legacy_record_does_not_switch_off_a_genuine_user_curve(geom_file):
    # CodeRabbit #924: a leftover non-native Pts/SubCrv(D) record sent a block
    # with a real user curve down the legacy migration, which switched the
    # curve off and dropped its Sub Curve(D) record.
    block = THREE_POINT_CURVE + [
        "BC User HTab Sub Curve(D)= 0 \n",
        "BC User HTab Pts/SubCrv(D)= 50\n",
    ]
    _replace_user_block(geom_file, block)

    result = GeomBridge.set_htab(geom_file, *LOCATION, max_flow=60000.0, validate=False)

    assert result["migrated_legacy_records"] is False
    assert "".join(block) in geom_file.read_text(encoding="utf-8")
    assert "BC HTab MaxFlow=60000" in _htab_block(geom_file)


def test_enabling_a_declared_curve_without_rows_is_refused(geom_file):
    # CodeRabbit #924: a FreeFlow(D)= 2 count with no data rows passed the
    # count check, so set_htab enabled a curve that does not exist.
    _replace_user_block(geom_file, [
        "BC Use User HTab Curves=0\n",
        "BC User HTab FreeFlow(D)= 2 \n",
    ])
    original = geom_file.read_bytes()

    with pytest.raises(ValueError, match="user-entered rating curves"):
        GeomBridge.set_htab(geom_file, *LOCATION, use_user_curves=-1, validate=False)

    assert geom_file.read_bytes() == original


def test_enabling_a_genuine_two_point_curve_is_allowed(geom_file):
    curve = [
        "BC Use User HTab Curves=0\n",
        "BC User HTab FreeFlow(D)= 2 \n",
        "     200   50000     210   55000\n",
    ]
    _replace_user_block(geom_file, curve)

    result = GeomBridge.set_htab(geom_file, *LOCATION, use_user_curves=-1, validate=False)

    assert result["use_user_curves"] == -1
    text = geom_file.read_text(encoding="utf-8")
    assert "BC Use User HTab Curves=-1" in text
    assert "".join(curve[1:]) in text
