"""A deck whose low chord HEC-RAS left blank reads and round-trips.

The Culvert Hydraulics example's crossing at Beaver Creek/Kentwood RS 5.4 is a
culvert-only roadway. Its deck block stores the station and elevation vectors
and, for the low chord, a line of spaces::

    30,40,2.6,0, 6, 6, , , 0.95, 0, 0,0,,
           0     450     450     647     647    2000
      216.93  216.93  216.93  216.93  216.93  216.93
    <48 spaces>

``GeomBridge.get_deck`` used to skip the blank fields and fail with
"Expected 6 fixed-width values, found 0".
"""

from __future__ import annotations

import math
import shutil
from pathlib import Path

import pytest

from ras_commander import RasExamples
from ras_commander.geom import GeomBridge

LOCATION = ("Beaver Creek", "Kentwood", "5.4")


@pytest.fixture(scope="module")
def culvert_project(tmp_path_factory) -> Path:
    root = tmp_path_factory.mktemp("culvert_deck")
    return Path(RasExamples.extract_project("Culvert Hydraulics", output_path=root))


@pytest.fixture
def geom_file(culvert_project, tmp_path) -> Path:
    target = tmp_path / "Beav_Culvert.g01"
    shutil.copy2(culvert_project / "Beav_Culvert.g01", target)
    return target


def _deck_block(geom_file: Path) -> list[str]:
    lines = geom_file.read_text(encoding="utf-8").splitlines()
    start = next(i for i, line in enumerate(lines) if line.startswith("Deck Dist Width WeirC"))
    end = next(i for i in range(start + 2, len(lines)) if "=" in lines[i])
    return lines[start:end]


def test_get_deck_reads_blank_low_chord_as_missing(geom_file):
    deck = GeomBridge.get_deck(geom_file, *LOCATION)

    assert len(deck) == 12
    assert deck["Location"].value_counts().to_dict() == {"upstream": 6, "downstream": 6}
    assert deck["Station"].tolist()[:6] == [0.0, 450.0, 450.0, 647.0, 647.0, 2000.0]
    assert (deck["Elevation"] == 216.93).all()
    assert all(math.isnan(value) for value in deck["LowChord"])


def test_htab_dict_reports_no_invert_for_a_blank_low_chord(geom_file):
    htab = GeomBridge.get_htab_dict(geom_file, *LOCATION)
    assert htab["invert"] is None


def test_set_deck_round_trip_keeps_the_blank_low_chord(geom_file):
    before = _deck_block(geom_file)
    deck = GeomBridge.get_deck(geom_file, *LOCATION)

    GeomBridge.set_deck(geom_file, *LOCATION, deck, create_backup=False)

    after = _deck_block(geom_file)
    assert len(after) == len(before)
    # The low-chord rows stay blank (rows 4 and 7 of the block).
    assert after[4].strip() == "" and after[7].strip() == ""
    assert len(after[4]) == len(before[4])
    reread = GeomBridge.get_deck(geom_file, *LOCATION)
    assert reread["Station"].tolist() == deck["Station"].tolist()
    assert reread["Elevation"].tolist() == deck["Elevation"].tolist()
    assert reread["LowChord"].isna().all()
