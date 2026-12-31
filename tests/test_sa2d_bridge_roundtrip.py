"""Round-trip tests for SA/2D connection bridge records (``Conn BR:``).

Editing one bridge record must leave every other byte of the block unchanged,
and fields the caller does not supply must survive inside the edited record.
"""

import math
import re

import pandas as pd
import pytest

from ras_commander import GeomLateral, RasExamples

NAME = "Test Bridge"

# One bridge block, one entry per record, laid out as HEC-RAS writes it. The deck
# limits, the last deck fields, the pier skew and the last pier fields are not the
# defaults. "BR Skew" occurs in HEC's Manning'snCalibra.g01; "Vendor Extension" is
# an invented record that stands for any type the library does not read.
BLOCK = {
    "bridge": "Conn BR: Bridge=-1,0,-1,-1, 0 ,0.3,0.5\n",
    "deck": (
        "Conn BR: Deck Dist Width WeirC Skew NumUp NumDn MinLoCord MaxHiCord MaxSubmerge Is_Ogee\n"
        "15,40,2.9,5, 4, 4,570.25,585.5, 0.95, 0, 1,2,3,4\n"
        "       0      20      80     100\n"
        "     580     581     582     583\n"
        "             575   575.5        \n"
        "       0      25      85     110\n"
        "     579     580     581     582\n"
        "             574   574.5        \n"
    ),
    "br_se_1": "Conn BR: BR SE=1,3\n       0 550.125      50     540     100  550.75\n",
    "br_bank_1": "Conn BR: BR Bank Stations=1,20,80\n",
    "br_mann_1": "Conn BR: BR Mann=1,2\n       0   .0355      50    .041\n",
    "br_se_2": "Conn BR: BR SE=2,2\n       0     549     110     548\n",
    "br_bank_2": "Conn BR: BR Bank Stations=2,25,85\n",
    "br_mann_2": "Conn BR: BR Mann=2,1\n       0     .04\n",
    "piers": (
        "Conn BR: Pier Skew, UpSta & Num, DnSta & Num=15,40, 2 ,45, 2 ,-1 , 4 , 6 ,1.5,2\n"
        "       4       4\n     540     575\n       4       4\n     539     574\n"
        "Conn BR: Pier Skew, UpSta & Num, DnSta & Num=  ,60, 2 ,65, 2 , 3 , 3 , 0 ,,\n"
        "       5       5\n     541     575\n       5       5\n     538     574\n"
    ),
    "coef": "Conn BR: BR Coef=-1 , 0 , 0 ,,,0.8,-1,,0,\n",
    "br_skew": "Conn BR: BR Skew=12.5\n",
    "vendor": "Conn BR: Vendor Extension= 1 , 20 ,,x\n     1.5        \n",
    "xs_se_1": "Conn BR: XS SE=1,2\n       0     552     100     551\n",
    "xs_bank_1": "Conn BR: XS Bank Stations=1,15,90\n",
    "xs_mann_1": "Conn BR: XS Mann=1,1\n       0    .035\n",
    "xs_se_2": "Conn BR: XS SE=2,2\n       0     547     110     546\n",
    "xs_bank_2": "Conn BR: XS Bank Stations=2,16,91\n",
    "xs_mann_2": "Conn BR: XS Mann=2,1\n       0    .045\n",
}
HEAD = (
    "Geom Title=Bridge Round Trip\n"
    "Connection=Test Bridge     ,0,0\n"
    "Connection Desc=caf\udce9\n"  # one byte that is not UTF-8
    "Connection Last Edited Time=Jan/01/2020 10:00:00\n"
    "Conn Routing Type= 32 \n"
)
TAIL = "BC Line Name=outlet\nBC Line Storage Area=A\n"


def _write(path, block):
    text = HEAD + "".join(block.values()) + TAIL
    path.write_bytes(text.replace("\n", "\r\n").encode("utf-8", "surrogateescape"))
    return path


def _read(path):
    """File text with the edit stamp fixed; asserts that every line ends in CRLF."""
    data = path.read_bytes()
    assert data.count(b"\n") == data.count(b"\r\n") == data.count(b"\r")
    text = data.decode("utf-8", "surrogateescape").replace("\r\n", "\n")
    return re.sub(
        r"(?m)^Connection Last Edited Time=.*$",
        "Connection Last Edited Time=Jan/01/2020 10:00:00",
        text,
    )


def _expected(**changed):
    return HEAD + "".join({**BLOCK, **changed}.values()) + TAIL


@pytest.fixture
def geom(tmp_path):
    return _write(tmp_path / "bridge.g01", BLOCK)


def _deck_rows(deck):
    return [
        (row.Location, row.Station, row.Elevation, None if math.isnan(row.LowChord) else row.LowChord)
        for row in deck.itertuples()
    ]


# --- deck ------------------------------------------------------------------


def test_blank_outer_low_chords_read_as_nan(geom):
    assert _deck_rows(GeomLateral.get_bridge_deck(geom, NAME)) == [
        ("upstream", 0, 580, None),
        ("upstream", 20, 581, 575),
        ("upstream", 80, 582, 575.5),
        ("upstream", 100, 583, None),
        ("downstream", 0, 579, None),
        ("downstream", 25, 580, 574),
        ("downstream", 85, 581, 574.5),
        ("downstream", 110, 582, None),
    ]


def test_low_chord_line_with_no_text_is_all_blank(tmp_path):
    """An editor can strip a line of blank fields down to nothing."""
    deck = BLOCK["deck"].replace("             575   575.5        \n", "\n")
    geom = _write(tmp_path / "bridge.g01", {**BLOCK, "deck": deck})
    rows = _deck_rows(GeomLateral.get_bridge_deck(geom, NAME))
    assert [row[3] for row in rows] == [None] * 4 + [None, 574, 574.5, None]
    assert rows[4] == ("downstream", 0, 579, None)


def test_deck_limits_are_read(geom):
    deck = GeomLateral.get_bridge_data(geom, NAME)["deck"]
    assert (deck["MinLoCord"], deck["MaxHiCord"]) == (570.25, 585.5)


def test_deck_edit_keeps_blanks_and_unsupplied_fields(geom):
    deck = GeomLateral.get_bridge_deck(geom, NAME)
    deck.loc[deck["Location"] == "upstream", "Elevation"] += 1
    GeomLateral.set_bridge_deck(geom, NAME, deck, create_backup=False)
    assert _read(geom) == _expected(
        deck=BLOCK["deck"].replace(
            "     580     581     582     583\n             575", "     581     582     583     584\n             575"
        )
    )


def test_deck_point_count_change_updates_only_the_counts(geom):
    deck = GeomLateral.get_bridge_deck(geom, NAME).drop(index=0)
    GeomLateral.set_bridge_deck(geom, NAME, deck, create_backup=False)
    assert "\n15,40,2.9,5, 3, 4,570.25,585.5, 0.95, 0, 1,2,3,4\n" in _read(geom)


def test_supplied_distance_and_weir_coefficient_are_written(geom):
    deck = GeomLateral.get_bridge_deck(geom, NAME)
    GeomLateral.set_bridge_deck(
        geom, NAME, deck, deck_distance=50.0, weir_coef=2.6, create_backup=False
    )
    assert _read(geom) == _expected(deck=BLOCK["deck"].replace("15,40,2.9,", "50,40,2.6,"))


@pytest.mark.parametrize(
    "skeleton,expected",
    [
        ("0,0,0,0, 0, 0, , , 0.98, 0, 0,0,,", "50,0,2.6,0, 4, 4, , , 0.98, 0, 0,0,,"),
        # Empty deck records in BaldEagleDamBrk.g03 and Manning'snCalibra.g01.
        (",10,2.6,0, 0, 0, , , 0.98, 0, 0,0,,", "50,10,2.6,0, 4, 4, , , 0.98, 0, 0,0,,"),
        (",30,3,0, 0, 0, , , 0.98, 0, 0,0,,", "50,30,3,0, 4, 4, , , 0.98, 0, 0,0,,"),
    ],
)
def test_new_deck_in_an_empty_record_gets_the_defaults(tmp_path, geom, skeleton, expected):
    deck = GeomLateral.get_bridge_deck(geom, NAME)
    header = BLOCK["deck"].splitlines(keepends=True)[0]
    empty = _write(tmp_path / "empty.g01", {**BLOCK, "deck": f"{header}{skeleton}\n"})
    GeomLateral.set_bridge_deck(empty, NAME, deck, create_backup=False)
    points = "".join(BLOCK["deck"].splitlines(keepends=True)[2:])
    assert _read(empty) == _expected(deck=f"{header}{expected}\n{points}")


def test_deck_is_created_after_the_bridge_record_when_missing(tmp_path, geom):
    deck = GeomLateral.get_bridge_deck(geom, NAME)
    bare = _write(tmp_path / "bare.g01", {**BLOCK, "deck": ""})
    GeomLateral.set_bridge_deck(bare, NAME, deck, create_backup=False)
    lines = BLOCK["deck"].splitlines(keepends=True)
    lines[1] = "50,0,2.6,0, 4, 4, , , 0.98, 0, 0,0,,\n"
    assert _read(bare) == _expected(deck="".join(lines))


def test_unreadable_deck_is_refused_without_writing(tmp_path, geom):
    deck = GeomLateral.get_bridge_deck(geom, NAME)
    short = "".join(BLOCK["deck"].splitlines(keepends=True)[:4])
    broken = _write(tmp_path / "broken.g01", {**BLOCK, "deck": short})
    before = broken.read_bytes()
    with pytest.raises(ValueError):
        GeomLateral.set_bridge_deck(broken, NAME, deck, create_backup=False)
    assert broken.read_bytes() == before


# --- piers -----------------------------------------------------------------

LONG_PIER = (
    "Conn BR: Pier Skew, UpSta & Num, DnSta & Num=  ,40, 12 ,45, 11 , 0 , 0 , 0 ,,\n"
    "       1       2       3       4       5       6       7       8       9      10\n"
    "      11      12\n"
    "     501     502     503     504     505     506     507     508     509     510\n"
    "     511     512\n"
    "       1       2       3       4       5       6       7       8       9      10\n"
    "      11\n"
    "     601     602     603     604     605     606     607     608     609     610\n"
    "     611\n"
)


def test_pier_vectors_longer_than_one_line(tmp_path):
    second = "".join(BLOCK["piers"].splitlines(keepends=True)[5:])
    block = {**BLOCK, "piers": LONG_PIER + second}
    geom = _write(tmp_path / "bridge.g01", block)
    piers = GeomLateral.get_bridge_piers(geom, NAME)
    assert len(piers) == 2
    assert piers.loc[0, "UpstreamWidths"] == list(range(1, 13))
    assert piers.loc[0, "UpstreamElevations"] == list(range(501, 513))
    assert piers.loc[0, "DownstreamWidths"] == list(range(1, 12))
    assert piers.loc[0, "DownstreamElevations"] == list(range(601, 612))
    assert piers.loc[1, "UpstreamElevations"] == [541, 575]
    assert len(GeomLateral.get_bridge_xs(geom, NAME)) == 3
    assert GeomLateral.get_bridge_data(geom, NAME)["coefficients"][5] == "0.8"

    records = piers.to_dict("records")
    records[0]["UpstreamWidths"] = [2.5] * 12
    GeomLateral.set_bridge_piers(geom, NAME, records, create_backup=False)
    wide = LONG_PIER.splitlines(keepends=True)
    wide[1:3] = ["     2.5" * 10 + "\n", "     2.5" * 2 + "\n"]
    assert _read(geom) == _expected(piers="".join(wide) + second)


def test_pier_edit_keeps_skew_and_last_fields(geom):
    piers = GeomLateral.get_bridge_piers(geom, NAME)
    assert piers.loc[0, "Skew"] == 15
    piers.loc[0, "UpstreamStation"] = 41.5
    GeomLateral.set_bridge_piers(geom, NAME, piers, create_backup=False)
    assert _read(geom) == _expected(piers=BLOCK["piers"].replace("=15,40,", "=15,41.5,"))


def test_pier_keys_the_caller_omits_keep_their_values(geom):
    GeomLateral.set_bridge_piers(
        geom, NAME, [{"UpstreamStation": 42}, {"PierIndex": 2, "Skew": 3}], create_backup=False
    )
    assert _read(geom) == _expected(
        piers=BLOCK["piers"].replace("=15,40,", "=15,42,").replace("=  ,60,", "=3,60,")
    )


@pytest.mark.parametrize("keep", ["PierIndex", "stations"])
def test_removing_a_pier_does_not_move_its_fields_to_another(geom, keep):
    piers = GeomLateral.get_bridge_piers(geom, NAME).iloc[1:]
    if keep == "stations":
        piers = piers.drop(columns="PierIndex")
    GeomLateral.set_bridge_piers(geom, NAME, piers, create_backup=False)
    second = "".join(BLOCK["piers"].splitlines(keepends=True)[5:])
    assert _read(geom) == _expected(piers=second)


def test_replaced_pier_does_not_inherit_from_a_pier_that_stays(geom):
    """Same pier count, but the second pier moved to first place and a new one follows it."""
    second = GeomLateral.get_bridge_piers(geom, NAME).to_dict("records")[1]
    second.pop("PierIndex")
    new = {**second, "UpstreamStation": 70, "DownstreamStation": 75}
    new.pop("Skew")
    GeomLateral.set_bridge_piers(geom, NAME, [second, new], create_backup=False)
    lines = BLOCK["piers"].splitlines(keepends=True)[5:]
    header = "Conn BR: Pier Skew, UpSta & Num, DnSta & Num=  ,70, 2 ,75, 2 , 0 , 0 , 0 ,,\n"
    assert _read(geom) == _expected(piers="".join(lines + [header] + lines[1:]))


def test_added_pier_gets_native_defaults(geom):
    piers = GeomLateral.get_bridge_piers(geom, NAME).to_dict("records")
    piers.append(
        {
            "PierIndex": 3,
            "UpstreamStation": 70.0,
            "DownstreamStation": 75.0,
            "UpstreamWidths": [3.0, 3.0],
            "UpstreamElevations": [542.0, 576.0],
            "DownstreamWidths": [3.0, 3.0],
            "DownstreamElevations": [537.0, 576.0],
        }
    )
    GeomLateral.set_bridge_piers(geom, NAME, piers, create_backup=False)
    added = (
        "Conn BR: Pier Skew, UpSta & Num, DnSta & Num=  ,70, 2 ,75, 2 , 0 , 0 , 0 ,,\n"
        "       3       3\n     542     576\n       3       3\n     537     576\n"
    )
    assert _read(geom) == _expected(piers=BLOCK["piers"] + added)


def test_clearing_piers_leaves_the_rest(geom):
    GeomLateral.set_bridge_piers(geom, NAME, [], create_backup=False)
    assert _read(geom) == _expected(piers="")


def test_pier_vector_length_mismatch_is_refused(geom):
    before = geom.read_bytes()
    piers = GeomLateral.get_bridge_piers(geom, NAME).to_dict("records")
    piers[0]["UpstreamWidths"] = [4.0]
    with pytest.raises(ValueError, match="same length"):
        GeomLateral.set_bridge_piers(geom, NAME, piers, create_backup=False)
    assert geom.read_bytes() == before


PIER_1 = "".join(BLOCK["piers"].splitlines(keepends=True)[:5])
PIER_2 = "".join(BLOCK["piers"].splitlines(keepends=True)[5:])


def _pier_records(geom, *drop):
    records = GeomLateral.get_bridge_piers(geom, NAME).to_dict("records")
    return [{k: v for k, v in record.items() if k not in drop} for record in records]


def _refused(geom, call, match):
    """The call raises ValueError and the file keeps its bytes."""
    before = geom.read_bytes()
    with pytest.raises(ValueError, match=match):
        call()
    assert geom.read_bytes() == before


def _set_piers(geom, piers):
    GeomLateral.set_bridge_piers(geom, NAME, piers, create_backup=False)


def test_pier_moved_to_the_old_stations_of_a_numbered_pier_does_not_inherit_from_it(geom):
    first, second = _pier_records(geom)
    first.update(UpstreamStation=30, DownstreamStation=35)
    for key in ("PierIndex", "Skew"):
        second.pop(key)
    second.update(UpstreamStation=40, DownstreamStation=45)
    _set_piers(geom, [first, second])
    assert _read(geom) == _expected(
        piers=PIER_1.replace("=15,40, 2 ,45,", "=15,30, 2 ,35,")
        + PIER_2.replace("=  ,60, 2 ,65,", "=  ,40, 2 ,45,")
    )


def test_pier_that_matches_nothing_is_new(geom):
    """Pier 2 of three takes the stations pier 1 had; no original is free for it by station."""
    first, second = _pier_records(geom)
    new = {"UpstreamStation": 40, "DownstreamStation": 45}
    first.update(UpstreamStation=30, DownstreamStation=35)
    _set_piers(geom, [first, new, second])
    added = "Conn BR: Pier Skew, UpSta & Num, DnSta & Num=  ,40, 0 ,45, 0 , 0 , 0 , 0 ,,\n"
    assert _read(geom) == _expected(
        piers=PIER_1.replace("=15,40, 2 ,45,", "=15,30, 2 ,35,") + added + PIER_2
    )


@pytest.mark.parametrize("same", ["supplied", "existing"])
def test_piers_at_the_same_stations_need_a_pier_index(tmp_path, geom, same):
    if same == "supplied":
        first = _pier_records(geom, "PierIndex")[0]
        piers = [first, dict(first)]
    else:
        block = {**BLOCK, "piers": PIER_1 + PIER_2.replace("60, 2 ,65", "40, 2 ,45")}
        geom = _write(tmp_path / "same.g01", block)
        piers = _pier_records(geom, "PierIndex")
    _refused(geom, lambda: _set_piers(geom, piers), "supply PierIndex")


def test_duplicate_pier_index_is_refused(geom):
    first, second = _pier_records(geom)
    second["PierIndex"] = 1
    _refused(geom, lambda: _set_piers(geom, [first, second]), "PierIndex 1 is supplied more than once")


def test_pier_table_read_before_a_delete_is_refused(geom):
    old = _pier_records(geom)
    _set_piers(geom, old[1:])
    _refused(geom, lambda: _set_piers(geom, old[1:]), "PierIndex 2 is not in the file")


@pytest.mark.parametrize("index", ["1", "1.0", 1.0])
def test_whole_number_pier_index_is_accepted(geom, index):
    first, second = _pier_records(geom)
    first.update(PierIndex=index, UpstreamStation=41)
    _set_piers(geom, [first, second])
    assert _read(geom) == _expected(piers=BLOCK["piers"].replace("=15,40,", "=15,41,"))


@pytest.mark.parametrize("index", ["abc", 1.5, "1.5", 0, -1, float("inf")])
def test_other_pier_index_is_refused(geom, index):
    first, second = _pier_records(geom)
    first["PierIndex"] = index
    _refused(geom, lambda: _set_piers(geom, [first, second]), "PierIndex must be a whole number")


@pytest.mark.parametrize("piers", [[{}], [{"PierIndex": 1}, {}]])
def test_empty_pier_record_is_refused(geom, piers):
    _refused(geom, lambda: _set_piers(geom, piers), "empty")


def test_empty_pier_table_clears_the_piers(geom):
    _set_piers(geom, pd.DataFrame())
    assert _read(geom) == _expected(piers="")


@pytest.mark.parametrize("key", ["UpstreamStation", "DownstreamStation"])
def test_new_pier_needs_both_stations(geom, key):
    new = {"UpstreamStation": 70, "DownstreamStation": 75}
    new.pop(key)
    _refused(geom, lambda: _set_piers(geom, _pier_records(geom) + [new]), f"{key} is required")


@pytest.mark.parametrize("value", ["", " ", "\t"])
@pytest.mark.parametrize("key", ["UpstreamStation", "DownstreamStation"])
@pytest.mark.parametrize("number", [1, 3])
def test_blank_text_is_not_a_station(geom, key, value, number):
    pier = {"PierIndex": number, "UpstreamStation": 70, "DownstreamStation": 75, key: value}
    _refused(geom, lambda: _set_piers(geom, [pier]), f"{key} is required")


@pytest.mark.parametrize("numbered", [[], [{"PierIndex": 1}, {"PierIndex": 2}]])
def test_new_piers_at_the_same_stations_are_refused(geom, numbered):
    new = {"UpstreamStation": 111, "DownstreamStation": 112}
    _refused(geom, lambda: _set_piers(geom, [*numbered, new, dict(new)]), "supply PierIndex")


@pytest.mark.parametrize("numbered", [False, True])
def test_omitted_stations_cannot_put_two_piers_in_one_place(geom, numbered):
    """Stations a row omits come from the file, and can repeat another row's."""
    first, second = GeomLateral.get_bridge_piers(geom, NAME).to_dict("records")
    if numbered:
        stations = {key: second[key] for key in ("UpstreamStation", "DownstreamStation")}
        piers = [{"PierIndex": 1}, {"PierIndex": 2, "Skew": 3}, stations]
    else:
        piers = [
            {"UpstreamStation": second["UpstreamStation"]},
            {"DownstreamStation": first["DownstreamStation"], "Skew": 3},
        ]
    _refused(geom, lambda: _set_piers(geom, pd.DataFrame(piers)), "supply PierIndex")


PIER_VALUES = {
    "Skew": 7,
    "UpstreamStation": 61,
    "DownstreamStation": 66,
    "UpstreamWidths": [2, 2, 2],
    "UpstreamElevations": [541, 560, 575],
    "DownstreamWidths": [2, 2, 2],
    "DownstreamElevations": [538, 560, 574],
}


@pytest.mark.parametrize("missing", [float("nan"), None, pd.NA])
@pytest.mark.parametrize("omitted", [*PIER_VALUES, "all"])
def test_missing_cells_of_a_pier_table_keep_the_values_in_the_file(tmp_path, geom, omitted, missing):
    """pandas fills the cells a row omits, so a table and a list of dicts must agree."""
    vector = omitted.replace("Widths", "").replace("Elevations", "")
    first = {
        key: value for key, value in PIER_VALUES.items()
        if omitted != "all" and key != omitted
        # Widths and elevations have to be supplied together when the count changes.
        and not (vector != omitted and key in (f"{vector}Widths", f"{vector}Elevations"))
    }
    rows = [{"PierIndex": 1, **first}, {"PierIndex": 2, **PIER_VALUES, "UpstreamStation": 90}]
    table = geom
    listed = _write(tmp_path / "listed.g01", BLOCK)
    explicit = _write(tmp_path / "explicit.g01", BLOCK)
    _set_piers(listed, rows)
    _set_piers(table, pd.DataFrame(rows))
    _set_piers(explicit, [{**dict.fromkeys(PIER_VALUES, missing), **row} for row in rows])
    assert _read(table) == _read(listed) == _read(explicit)
    old = _write(tmp_path / "old.g01", BLOCK)
    old = GeomLateral.get_bridge_piers(old, NAME).iloc[0]
    new = GeomLateral.get_bridge_piers(table, NAME).iloc[0]
    for key, value in PIER_VALUES.items():
        assert new[key] == (value if key in first else old[key]), key


def test_empty_lists_in_a_pier_table_clear_the_points(geom):
    piers = GeomLateral.get_bridge_piers(geom, NAME)
    for key in ("UpstreamWidths", "UpstreamElevations"):
        piers.at[0, key] = []
    _set_piers(geom, piers)
    lines = PIER_1.replace("40, 2 ,", "40, 0 ,").splitlines(keepends=True)
    assert _read(geom) == _expected(piers=lines[0] + "".join(lines[3:]) + PIER_2)


def test_missing_values_inside_a_pier_list_are_refused(geom):
    piers = _pier_records(geom)
    piers[0].update(UpstreamWidths=[float("nan")], UpstreamElevations=[float("nan")])
    _refused(geom, lambda: _set_piers(geom, piers), "finite")


def test_pier_skew_is_blanked_by_empty_text(geom):
    _set_piers(geom, [{"PierIndex": 1, "Skew": ""}, {"PierIndex": 2}])
    assert _read(geom) == _expected(piers=BLOCK["piers"].replace("=15,40,", "=,40,"))


def test_station_text_the_reader_cannot_parse_is_kept(tmp_path):
    block = {**BLOCK, "piers": BLOCK["piers"].replace("=15,40,", "=15,abc,")}
    geom = _write(tmp_path / "text.g01", block)
    _set_piers(geom, GeomLateral.get_bridge_piers(geom, NAME))
    assert _read(geom) == _expected(piers=block["piers"])


EXTENSION = "Conn BR: Extension=abc\n     1.5\n"


def test_records_between_piers_stay_in_place(tmp_path):
    block = {**BLOCK, "piers": PIER_1 + EXTENSION + PIER_2}
    geom = _write(tmp_path / "bridge.g01", block)
    piers = _pier_records(geom)
    _set_piers(geom, piers)
    assert _read(geom) == _expected(piers=block["piers"])
    piers[1]["Skew"] = 3
    _set_piers(geom, piers)
    assert _read(geom) == _expected(piers=block["piers"].replace("=  ,60,", "=3,60,"))


@pytest.mark.parametrize("change", ["reorder", "remove", "add", "clear"])
def test_piers_with_records_between_them_keep_their_order_and_number(tmp_path, change):
    geom = _write(tmp_path / "bridge.g01", {**BLOCK, "piers": PIER_1 + EXTENSION + PIER_2})
    piers = _pier_records(geom)
    piers = {
        "reorder": piers[::-1],
        "remove": piers[:1],
        "add": piers + [{"UpstreamStation": 70, "DownstreamStation": 75}],
        "clear": [],
    }[change]
    _refused(geom, lambda: _set_piers(geom, piers), "stand between the piers")


@pytest.mark.parametrize("change", ["reorder", "add"])
def test_piers_that_end_a_file_without_a_newline(tmp_path, change):
    names = list(BLOCK)
    head = HEAD + "".join(BLOCK[name] for name in names[:names.index("piers")])
    geom = tmp_path / "bridge.g01"
    text = head + PIER_1 + PIER_2.rstrip("\n")
    geom.write_bytes(text.replace("\n", "\r\n").encode("utf-8", "surrogateescape"))
    piers = _pier_records(geom)
    if change == "reorder":
        _set_piers(geom, piers[::-1])
        expected = PIER_2 + PIER_1
    else:
        _set_piers(geom, piers + [{"UpstreamStation": 70, "DownstreamStation": 75}])
        expected = (
            PIER_1 + PIER_2
            + "Conn BR: Pier Skew, UpSta & Num, DnSta & Num=  ,70, 0 ,75, 0 , 0 , 0 , 0 ,,\n"
        )
    assert _read(geom) == (head + expected).rstrip("\n")


# --- malformed or ambiguous input ------------------------------------------


@pytest.mark.parametrize("count", ["?", "-1", "1.5"])
@pytest.mark.parametrize(
    "record,old,new",
    [
        ("deck", "15,40,2.9,5, 4, 4,", "15,40,2.9,5, {}, 4,"),
        ("deck", "15,40,2.9,5, 4, 4,", "15,40,2.9,5, 4, {},"),
        ("piers", "=15,40, 2 ,45, 2 ,", "=15,40, {} ,45, 2 ,"),
        ("piers", "=15,40, 2 ,45, 2 ,", "=15,40, 2 ,45, {} ,"),
        ("br_se_1", "BR SE=1,3", "BR SE=1,{}"),
        ("br_mann_1", "BR Mann=1,2", "BR Mann=1,{}"),
    ],
)
def test_unreadable_point_count_is_refused(tmp_path, geom, record, old, new, count):
    deck = GeomLateral.get_bridge_deck(geom, NAME)
    points = pd.DataFrame({"Station": [0], "Elevation": [1]})
    bad = _write(
        tmp_path / "bad.g01", {**BLOCK, record: BLOCK[record].replace(old, new.format(count))}
    )

    def call():
        if record == "deck":
            GeomLateral.set_bridge_deck(bad, NAME, deck, create_backup=False)
        elif record == "piers":
            _set_piers(bad, [{"UpstreamStation": 1, "DownstreamStation": 2}])
        else:
            GeomLateral.set_bridge_xs(
                bad, NAME, points, mannings_n=[(0, 0.03)], create_backup=False
            )

    _refused(bad, call, "must be a whole number|Expected the deck values")


def _edit_record(geom, record):
    """Replace one record with valid values, whatever the file holds for it now."""
    if record == "deck":
        deck = pd.DataFrame(
            {"Location": ["upstream", "downstream"], "Station": 0, "Elevation": 9, "LowChord": 8}
        )
        GeomLateral.set_bridge_deck(geom, NAME, deck, create_backup=False)
    elif record == "piers":
        _set_piers(geom, [{"PierIndex": 1, "UpstreamStation": 41}])
    elif record == "coef":
        GeomLateral.set_bridge_coefficients(geom, NAME, [7], create_backup=False)
    else:
        xs = pd.DataFrame({"Station": [0], "Elevation": [1]})
        GeomLateral.set_bridge_xs(
            geom, NAME, xs, bank_stations=(1, 2), mannings_n=[(0, 0.03)], create_backup=False
        )


@pytest.mark.parametrize(
    "record,old,new",
    [
        ("deck", "5, 4, 4,", "5, 3, 4,"),
        ("deck", "5, 4, 4,", "5, 5, 4,"),
        ("deck", "5, 4, 4,", "5, 4, 3,"),
        ("deck", "5, 4, 4,", "5, 4, 5,"),
        ("deck", "5, 4, 4,", "5, 4, 0,"),
        ("deck", "      80     100\n", "      80     100     120\n"),
        ("deck", "     580     581     582     583\n", "     580             582     583\n"),
        ("piers", "40, 2 ,45, 2 ", "40, 1 ,45, 2 "),
        ("piers", "40, 2 ,45, 2 ", "40, 3 ,45, 2 "),
        ("piers", "40, 2 ,45, 2 ", "40, 2 ,45, 1 "),
        ("piers", "40, 2 ,45, 2 ", "40, 2 ,45, 3 "),
        ("piers", "40, 2 ,45, 2 ", "40, 2 ,45, 0 "),
        ("br_se_1", "SE=1,3", "SE=1,0"),
        ("br_se_1", "SE=1,3", "SE=1,2"),
        ("br_se_1", "SE=1,3", "SE=1,4"),
        ("br_mann_1", "Mann=1,2", "Mann=1,0"),
        ("br_mann_1", "Mann=1,2", "Mann=1,1"),
        ("br_mann_1", "Mann=1,2", "Mann=1,3"),
    ],
)
def test_point_count_that_disagrees_with_the_data_is_refused(tmp_path, record, old, new):
    assert old in BLOCK[record]
    text = BLOCK[record].replace(old, new, 1)
    geom = _write(tmp_path / "bad.g01", {**BLOCK, record: text})
    _refused(geom, lambda: _edit_record(geom, record), "(More|Less) data than the point counts")
    with pytest.raises(ValueError, match="data than the point counts"):
        GeomLateral.get_bridge_data(geom, NAME)


ONE_RECORD = ["deck", "piers", "br_se_1", "br_bank_1", "br_mann_1", "coef"]


def _label(record):
    """The start of a record's header, up to the side number in a section."""
    header = BLOCK[record].splitlines()[0]
    return header[:header.index(",") + 1] if record[-1] in "12" else header.split("=")[0]


@pytest.mark.parametrize("record", ONE_RECORD)
def test_data_rows_after_a_blank_line_are_refused(tmp_path, record):
    text = BLOCK[record] + "\n        \n     555     888\n"
    geom = _write(tmp_path / "bad.g01", {**BLOCK, record: text})
    _refused(geom, lambda: _edit_record(geom, record), "More data than")


@pytest.mark.parametrize("record", ONE_RECORD)
def test_blank_lines_after_a_record_are_kept(tmp_path, geom, record):
    spaced = _write(tmp_path / "blank.g01", {**BLOCK, record: BLOCK[record] + "\n        \n"})
    _edit_record(spaced, record)
    _edit_record(geom, record)
    after = _label(list(BLOCK)[list(BLOCK).index(record) + 1])
    assert _read(geom).count(after) == 1
    assert _read(spaced) == _read(geom).replace(after, "\n        \n" + after)


@pytest.mark.parametrize("record", ["deck", "br_se_1", "br_bank_1", "br_mann_1", "coef"])
def test_record_that_occurs_twice_is_refused(tmp_path, record):
    geom = _write(tmp_path / "twice.g01", {**BLOCK, record: BLOCK[record] * 2})
    _refused(geom, lambda: _edit_record(geom, record), "More than one Conn BR:")


@pytest.mark.parametrize("record", ONE_RECORD)
def test_spacing_of_a_keyword_is_kept(tmp_path, geom, record):
    text = BLOCK[record].replace("Conn BR:", "  Conn  BR:", 1)
    spaced = _write(tmp_path / "spaced.g01", {**BLOCK, record: text})
    _edit_record(spaced, record)
    _edit_record(geom, record)
    label = _label(record)
    assert _read(spaced) == _read(geom).replace(label, label.replace("Conn BR:", "  Conn  BR:"), 1)


def test_section_header_without_a_point_count_is_edited_in_place(tmp_path, geom):
    bare = _write(
        tmp_path / "bare.g01",
        {**BLOCK, "br_se_1": "Conn BR: BR SE=1\n", "br_bank_1": "Conn BR: BR Bank Stations=1\n",
         "br_mann_1": "Conn BR: BR Mann=1\n"},
    )
    assert GeomLateral.get_bridge_data(bare, NAME)["bridge_xs"][0]["NumPoints"] == 0
    _edit_record(bare, "br_se_1")
    _edit_record(geom, "br_se_1")
    assert _read(bare) == _read(geom)


@pytest.mark.parametrize(
    "after", ["", "Connection Desc=keep this\n", "Vendor Extension=abc,1,2,3,0,0\n", "\n", "15,40\n"]
)
def test_deck_without_its_line_of_values_is_refused(tmp_path, after):
    deck = BLOCK["deck"].splitlines(keepends=True)[0] + after
    geom = _write(tmp_path / "bad.g01", {**BLOCK, "deck": deck})
    _refused(geom, lambda: _edit_record(geom, "deck"), "Expected the deck values")


@pytest.mark.parametrize("location", ["Upstream", "up", None, float("nan")])
def test_deck_row_without_a_known_location_is_refused(geom, location):
    deck = GeomLateral.get_bridge_deck(geom, NAME)
    deck.loc[0, "Location"] = location
    _refused(
        geom,
        lambda: GeomLateral.set_bridge_deck(geom, NAME, deck, create_backup=False),
        "Location must be",
    )


@pytest.mark.parametrize(
    "points",
    [[(0, 0.03, 50)], [(0,)], [(0, 0.03, 50), (0.04, 100, 0.05)], [None], [0.03]],
)
def test_mannings_n_must_be_pairs(geom, points):
    xs = GeomLateral.get_bridge_xs(geom, NAME)
    _refused(
        geom,
        lambda: GeomLateral.set_bridge_xs(
            geom, NAME, xs, mannings_n=points, create_backup=False
        ),
        "unpack",
    )


@pytest.mark.parametrize(
    "field,value",
    [
        (field, value)
        for field in ("UpstreamStation", "DownstreamStation", "Skew", "distance", "weir", "bank", "coef")
        for value in ("abc", float("inf"))
    ]
    + [("distance", float("nan")), ("weir", float("nan")), ("bank", float("nan")), ("coef", float("nan"))],
)
def test_header_field_that_is_not_a_finite_number_is_refused(geom, field, value):
    piers = _pier_records(geom)
    deck = GeomLateral.get_bridge_deck(geom, NAME)
    xs = GeomLateral.get_bridge_xs(geom, NAME)

    def call():
        if field == "distance":
            GeomLateral.set_bridge_deck(geom, NAME, deck, deck_distance=value, create_backup=False)
        elif field == "weir":
            GeomLateral.set_bridge_deck(geom, NAME, deck, weir_coef=value, create_backup=False)
        elif field == "bank":
            GeomLateral.set_bridge_xs(geom, NAME, xs, bank_stations=(1, value), create_backup=False)
        elif field == "coef":
            GeomLateral.set_bridge_coefficients(geom, NAME, [value], create_backup=False)
        else:
            piers[0][field] = value
            _set_piers(geom, piers)

    _refused(geom, call, "finite number")


def test_header_fields_keep_every_decimal(geom):
    """Comma fields have no fixed width, so a changed value is not cut to 8 characters."""
    piers = _pier_records(geom)
    piers[0].update(UpstreamStation=40.12345678, DownstreamStation=45.12345678)
    _set_piers(geom, piers)
    deck = GeomLateral.get_bridge_deck(geom, NAME)
    GeomLateral.set_bridge_deck(
        geom, NAME, deck, deck_distance=15.12345678, weir_coef=2.12345678, create_backup=False
    )
    GeomLateral.set_bridge_xs(
        geom, NAME, GeomLateral.get_bridge_xs(geom, NAME),
        bank_stations=(20.12345678, 80.12345678), create_backup=False,
    )
    GeomLateral.set_bridge_coefficients(geom, NAME, [0.12345678], create_backup=False)
    assert _read(geom) == _expected(
        deck=BLOCK["deck"].replace("15,40,2.9,", "15.12345678,40,2.12345678,"),
        br_bank_1="Conn BR: BR Bank Stations=1,20.12345678,80.12345678\n",
        piers=BLOCK["piers"].replace("=15,40, 2 ,45,", "=15,40.12345678, 2 ,45.12345678,"),
        coef=BLOCK["coef"].replace("=-1 ,", "=0.12345678 ,"),
    )


def test_numeric_text_is_written_as_supplied(geom):
    fields = GeomLateral.get_bridge_data(geom, NAME)["coefficients"]
    fields[0], fields[5] = "0.1234567890123456789", "0.80"
    GeomLateral.set_bridge_coefficients(geom, NAME, fields, create_backup=False)
    text = BLOCK["coef"].replace("=-1 ,", "=0.1234567890123456789 ,").replace(",0.8,", ",0.80,")
    assert _read(geom) == _expected(coef=text)


def test_python_number_text_is_not_copied_into_the_file(geom):
    """float() reads "1_0" as 10, but the geometry file cannot hold that text."""
    GeomLateral.set_bridge_coefficients(geom, NAME, ["1_0"], create_backup=False)
    assert _read(geom) == _expected(coef=BLOCK["coef"].replace("=-1 ,", "=10 ,"))


def test_deck_field_with_an_equals_sign_is_kept(tmp_path, geom):
    deck = GeomLateral.get_bridge_deck(geom, NAME)
    tagged = _write(
        tmp_path / "tagged.g01", {**BLOCK, "deck": BLOCK["deck"].replace("1,2,3,4", "1,2,tag=x,4")}
    )
    GeomLateral.set_bridge_deck(tagged, NAME, deck, deck_distance=22, create_backup=False)
    assert _read(tagged) == _expected(
        deck=BLOCK["deck"].replace("15,40,", "22,40,").replace("1,2,3,4", "1,2,tag=x,4")
    )


def test_empty_deck_with_an_equals_sign_in_a_field_can_be_filled(tmp_path, geom):
    """The parameter line has no keyword, so an equals sign there belongs to a field."""
    deck = GeomLateral.get_bridge_deck(geom, NAME)
    header = BLOCK["deck"].splitlines()[0]
    params = "0,0,0,0, 0, 0, , , 0.98, 0, 1,2,tag=x,4"
    empty = _write(tmp_path / "empty.g01", {**BLOCK, "deck": f"{header}\n{params}\n"})
    GeomLateral.set_bridge_deck(empty, NAME, deck, create_backup=False)
    text = _read(empty)
    assert "50,0,2.6,0," in text and "1,2,tag=x,4" in text
    pd.testing.assert_frame_equal(GeomLateral.get_bridge_deck(empty, NAME), deck)


def test_section_tables_are_read_wherever_they_stand(tmp_path):
    """The reader finds bank stations and Manning's n by keyword, as the writer does."""
    block = {**BLOCK, "br_se_1": BLOCK["br_se_1"].replace("1,3", "1,3,x") + EXTENSION}
    geom = _write(tmp_path / "bridge.g01", block)
    xs = GeomLateral.get_bridge_data(geom, NAME)["bridge_xs"][0]
    assert xs["Stations"] == [0, 50, 100]
    assert (xs["BankStationLeft"], xs["BankStationRight"]) == (20, 80)
    assert xs["ManningsN"] == [(0, 0.0355), (50, 0.041)]


def test_two_bridge_blocks_in_one_connection_are_refused(tmp_path):
    geom = _write(tmp_path / "two.g01", {**BLOCK, "second": "".join(BLOCK.values())})
    _refused(
        geom,
        lambda: GeomLateral.set_bridge_coefficients(geom, NAME, [1], create_backup=False),
        "more than one Conn BR: Bridge",
    )


def test_name_shared_by_two_connections_is_refused(tmp_path):
    """Two names that differ only in bytes that are not UTF-8 look the same to a caller."""
    block = "".join(BLOCK.values())
    text = "".join(
        HEAD.replace("Test Bridge ", f"Caf{byte}") + block for byte in ("\udce9", "\udce8")
    )
    geom = tmp_path / "names.g01"
    geom.write_bytes(text.replace("\n", "\r\n").encode("utf-8", "surrogateescape"))
    name = GeomLateral.get_connections(geom)["Name"].iloc[0]
    _refused(
        geom,
        lambda: GeomLateral.set_bridge_coefficients(geom, name, [1], create_backup=False),
        "Multiple connection blocks",
    )


# --- every setter ----------------------------------------------------------


def _edit_deck(geom):
    deck = GeomLateral.get_bridge_deck(geom, NAME)
    deck["Elevation"] += 1
    GeomLateral.set_bridge_deck(geom, NAME, deck, create_backup=False)


def _edit_piers(geom):
    piers = GeomLateral.get_bridge_piers(geom, NAME)
    piers["DownstreamStation"] += 1
    GeomLateral.set_bridge_piers(geom, NAME, piers, create_backup=False)


def _edit_section(getter, setter, side, **options):
    def edit(geom):
        xs = getter(geom, NAME, side=side)
        xs["Elevation"] += 1
        setter(geom, NAME, xs, side=side, create_backup=False, **options)

    return edit


def _edit_coefficients(geom):
    fields = GeomLateral.get_bridge_data(geom, NAME)["coefficients"]
    fields[5] = "0.9"
    GeomLateral.set_bridge_coefficients(geom, NAME, fields, create_backup=False)


BR = (GeomLateral.get_bridge_xs, GeomLateral.set_bridge_xs)
XS = (GeomLateral.get_bridge_approach_xs, GeomLateral.set_bridge_approach_xs)

# The section records after _edit_section raised every elevation by 1.
BR_SE_1 = "Conn BR: BR SE=1,3\n       0 551.125      50     541     100  551.75\n"
BR_SE_2 = "Conn BR: BR SE=2,2\n       0     550     110     549\n"
XS_SE_1 = "Conn BR: XS SE=1,2\n       0     553     100     552\n"
XS_SE_2 = "Conn BR: XS SE=2,2\n       0     548     110     547\n"


@pytest.mark.parametrize(
    "changed,edit",
    [
        (
            {
                "deck": BLOCK["deck"]
                .replace("     580     581     582     583\n   ", "     581     582     583     584\n   ")
                .replace("     579     580     581     582\n", "     580     581     582     583\n")
            },
            _edit_deck,
        ),
        ({"piers": BLOCK["piers"].replace(",45,", ",46,").replace(",65,", ",66,")}, _edit_piers),
        ({"br_se_1": BR_SE_1}, _edit_section(*BR, 1)),
        ({"br_se_2": BR_SE_2}, _edit_section(*BR, 2)),
        (
            {"br_se_1": BR_SE_1, "br_bank_1": "Conn BR: BR Bank Stations=1,1,2\n"},
            _edit_section(*BR, 1, bank_stations=(1, 2)),
        ),
        (
            {"br_se_2": BR_SE_2, "br_mann_2": "Conn BR: BR Mann=2,1\n       0   .0355\n"},
            _edit_section(*BR, 2, mannings_n=[(0, 0.0355)]),
        ),
        ({"xs_se_1": XS_SE_1}, _edit_section(*XS, 1)),
        ({"xs_se_2": XS_SE_2}, _edit_section(*XS, 2)),
        (
            {"xs_se_2": XS_SE_2, "xs_bank_2": "Conn BR: XS Bank Stations=2,1,2\n"},
            _edit_section(*XS, 2, bank_stations=(1, 2)),
        ),
        (
            {"xs_se_1": XS_SE_1, "xs_mann_1": "Conn BR: XS Mann=1,1\n       0   .0355\n"},
            _edit_section(*XS, 1, mannings_n=[(0, 0.0355)]),
        ),
        ({"coef": "Conn BR: BR Coef=-1 , 0 , 0 ,,,0.9,-1,,0,\n"}, _edit_coefficients),
    ],
)
def test_edit_changes_only_its_own_record(geom, changed, edit):
    edit(geom)
    assert _read(geom) == _expected(**changed)


def _rewrite_all(geom, name):
    """Read every record of a bridge and write it back unchanged."""
    data = GeomLateral.get_bridge_data(geom, name)
    if data["deck"]["Points"]:
        GeomLateral.set_bridge_deck(
            geom, name, GeomLateral.get_bridge_deck(geom, name), create_backup=False
        )
    if data["piers"]:
        GeomLateral.set_bridge_piers(
            geom, name, GeomLateral.get_bridge_piers(geom, name), create_backup=False
        )
    for key, (getter, setter) in (("bridge_xs", BR), ("approach_xs", XS)):
        for side in (1, 2):
            xs = data[key][side - 1]
            if xs["NumPoints"]:
                setter(
                    geom, name, getter(geom, name, side=side), side=side,
                    bank_stations=(xs["BankStationLeft"], xs["BankStationRight"]),
                    mannings_n=xs["ManningsN"], create_backup=False,
                )
    GeomLateral.set_bridge_coefficients(geom, name, data["coefficients"], create_backup=False)
    return data


def test_no_op_rewrite_changes_nothing(geom):
    before = _rewrite_all(geom, NAME)
    # repr() because NaN does not compare equal to itself.
    assert repr(GeomLateral.get_bridge_data(geom, NAME)) == repr(before)
    assert _read(geom) == _expected()


def test_hec_example_bridges_no_op_rewrite_is_byte_identical(tmp_path):
    project = RasExamples.extract_project("BaldEagleCrkMulti2D", output_path=tmp_path)
    geom = project / "BaldEagleDamBrk.g03"
    before = _read(geom)
    names = GeomLateral.get_connections(geom)["Name"].tolist()
    assert len(names) == 11
    for name in names:
        _rewrite_all(geom, name)
    assert _read(geom) == before


def test_hec_example_single_value_edits_change_single_lines(tmp_path):
    project = RasExamples.extract_project("BaldEagleCrkMulti2D", output_path=tmp_path)
    geom = project / "BaldEagleDamBrk.g03"
    name = "Hwy 220 Upper"

    def low_chord():
        deck = GeomLateral.get_bridge_deck(geom, name)
        deck.loc[[0, 5], "LowChord"] = float("nan")
        GeomLateral.set_bridge_deck(geom, name, deck, create_backup=False)

    def distance():
        deck = GeomLateral.get_bridge_deck(geom, name)
        GeomLateral.set_bridge_deck(geom, name, deck, deck_distance=6, create_backup=False)

    def skew():
        piers = GeomLateral.get_bridge_piers(geom, name)
        piers.loc[1, "Skew"] = 15
        GeomLateral.set_bridge_piers(geom, name, piers, create_backup=False)

    def elevation():
        xs = GeomLateral.get_bridge_xs(geom, name, side=2)
        xs.loc[0, "Elevation"] = 554.875
        GeomLateral.set_bridge_xs(geom, name, xs, side=2, create_backup=False)

    def coefficient():
        fields = GeomLateral.get_bridge_data(geom, name)["coefficients"]
        fields[5] = "0.9"
        GeomLateral.set_bridge_coefficients(geom, name, fields, create_backup=False)

    pier = "Conn BR: Pier Skew, UpSta & Num, DnSta & Num="
    for edit, old, new in (
        (low_chord, "     530     530     572     588     530     530", "             530     572     588     530        "),
        (distance, "5,95,2.6,0, 6, 6, , , 0.98, 0, 0,0,,", "6,95,2.6,0, 6, 6, , , 0.98, 0, 0,0,,"),
        (skew, f"{pier}  ,360, 2 ,210, 2 , 0 , 0 , 0 ,,", f"{pier}15,360, 2 ,210, 2 , 0 , 0 , 0 ,,"),
        (elevation, "       0  554.85    2.28  554.41", "       0 554.875    2.28  554.41"),
        (coefficient, "Conn BR: BR Coef= 1 , 0 , 0 ,,,0.8,0,,1,", "Conn BR: BR Coef= 1 , 0 , 0 ,,,0.9,0,,1,"),
    ):
        before = geom.read_bytes().splitlines(keepends=True)
        edit()
        after = geom.read_bytes().splitlines(keepends=True)
        assert len(after) == len(before)
        changed = [(a, b) for a, b in zip(before, after) if a != b]
        stamp, (was, now) = changed
        assert stamp[1].startswith(b"Connection Last Edited Time=")
        assert was.startswith(old.encode())
        assert now == was.replace(old.encode(), new.encode())


def test_hec_example_br_skew_record_survives(tmp_path):
    """HEC-RAS writes ``Conn BR: BR Skew=`` between the coefficients and the approach sections."""
    project = RasExamples.extract_project(
        "Example 24 - Mannings-n-Calibration", output_path=tmp_path
    )
    geom = project / "Manning'snCalibra.g01"
    before = _read(geom)
    assert before.count("Conn BR: BR Skew=0\n") == 20
    name = GeomLateral.get_connections(geom)["Name"].iloc[0]
    data = GeomLateral.get_bridge_data(geom, name)
    assert all(xs is not None for xs in data["approach_xs"])
    approach = pd.DataFrame({"Station": [0.0, 10.0], "Elevation": [300.0, 301.5]})
    GeomLateral.set_bridge_approach_xs(geom, name, approach, side=1, create_backup=False)
    GeomLateral.set_bridge_coefficients(geom, name, data["coefficients"], create_backup=False)
    pd.testing.assert_frame_equal(GeomLateral.get_bridge_approach_xs(geom, name, side=1), approach)
    assert _read(geom) == before.replace(
        "Conn BR: XS SE=1,0\n",
        "Conn BR: XS SE=1,2\n       0     300      10   301.5\n",
        1,
    )
