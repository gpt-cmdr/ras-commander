"""Completion contracts on native-layout HDF fixtures, including ghost cells."""

import hashlib
import os
import time

import h5py
import numpy as np
import pytest

from ras_commander.geom._preprocess_contract import (
    AREA,
    CALIBRATION,
    CELL_PRODUCTS,
    FACE_PRODUCTS,
    _projection_equal,
    invalidate_products,
    snapshot,
    validate,
)


CALIBRATION_DTYPE = [("Land Cover Name", "S32"), ("Base Manning's n Value", "f4")]


def calibration_case(tmp_path, before, after, dtype=CALIBRATION_DTYPE):
    """Snapshot an authored calibration fixture and validate its native replacement."""
    text, path, expected = fixture(tmp_path)
    with h5py.File(path, "r+") as hdf:
        hdf.create_dataset(CALIBRATION, data=np.array(before, dtype=dtype))
    captured = snapshot(text, path)
    expected["inputs"] = captured["inputs"]
    for key in ("calibration_skeleton_dtype", "calibration_table"):
        if key in captured:
            expected[key] = captured[key]
    with h5py.File(path, "r+") as hdf:
        del hdf[CALIBRATION]
        if after is not None:
            hdf.create_dataset(CALIBRATION, data=np.array(after, dtype=dtype))
    return validate(text, path, expected, time.time() - 1)


@pytest.mark.synthetic_hdf_layout
@pytest.mark.parametrize("before", [[(b"", np.nan)], []])
def test_empty_calibration_skeleton_can_expand_without_overrides(tmp_path, before):
    """Accept native class-name expansion of a blank or zero-row skeleton."""
    changed, missing, evidence = calibration_case(
        tmp_path, before, [(b"Water", np.nan), (b"Forest", np.nan)]
    )
    assert not changed and not missing
    assert evidence["inputs_preserved"]


@pytest.mark.synthetic_hdf_layout
@pytest.mark.parametrize("value", [0.04, np.inf, -np.inf])
def test_empty_calibration_skeleton_cannot_gain_numeric_override(tmp_path, value):
    """Reject finite or infinite values introduced during skeleton expansion."""
    changed, _, _ = calibration_case(tmp_path, [(b"", np.nan)], [(b"Forest", value)])
    assert CALIBRATION in changed


@pytest.mark.synthetic_hdf_layout
@pytest.mark.parametrize(
    "after",
    [None, [(b"Forest", np.nan)], [(b"Forest", 0.05)], [(b"Water", 0.04)]],
)
def test_authored_calibration_override_is_preserved_exactly(tmp_path, after):
    """Reject deletion, value changes and class reassociation of a base override."""
    changed, _, _ = calibration_case(tmp_path, [(b"Forest", 0.04)], after)
    assert CALIBRATION in changed


@pytest.mark.synthetic_hdf_layout
@pytest.mark.parametrize("after", [None, [(b"Forest", np.nan, np.nan)], [(b"Forest", np.nan, 0.06)]])
def test_regional_calibration_override_is_preserved_exactly(tmp_path, after):
    """Reject deletion or modification of a regional override."""
    dtype = [*CALIBRATION_DTYPE, ("Region", "f4")]
    changed, _, _ = calibration_case(tmp_path, [(b"Forest", np.nan, 0.05)], after, dtype)
    assert CALIBRATION in changed


@pytest.mark.synthetic_hdf_layout
def test_authored_calibration_row_order_is_not_an_override_change(tmp_path):
    """Accept and report reordered rows that keep every class value."""
    before = [(b"Water", 0.03), (b"Forest", 0.08)]
    changed, missing, evidence = calibration_case(tmp_path, before, before[::-1])
    assert not changed and not missing
    assert evidence["calibration_table"]["status"] == "equivalent_rewrite"
    assert evidence["calibration_table"]["rows_reordered"]


@pytest.mark.synthetic_hdf_layout
def test_empty_calibration_skeleton_rejects_duplicate_class_names(tmp_path):
    """Reject ambiguous duplicate native class names."""
    changed, _, _ = calibration_case(
        tmp_path, [(b"", np.nan)], [(b"Forest", np.nan), (b"Forest", np.nan)]
    )
    assert CALIBRATION in changed


@pytest.mark.synthetic_hdf_layout
@pytest.mark.parametrize("before", [[(b"", np.nan)], [(b"", np.nan), (b"", np.nan)]])
def test_unchanged_blank_calibration_table_passes(tmp_path, before):
    """Preserve unchanged blank tables through narrow or strict validation."""
    changed, missing, _ = calibration_case(tmp_path, before, before)
    assert not changed and not missing


@pytest.mark.synthetic_hdf_layout
def test_deleted_blank_calibration_table_is_rejected(tmp_path):
    """Require a captured blank table to remain present."""
    changed, missing, evidence = calibration_case(tmp_path, [(b"", np.nan)], None)
    assert CALIBRATION in changed and CALIBRATION in missing
    assert not evidence["products_complete"]


@pytest.mark.synthetic_hdf_layout
def test_named_all_nan_calibration_source_remains_strict(tmp_path):
    """Keep named all-NaN source tables on exact input hashing."""
    changed, _, _ = calibration_case(tmp_path, [(b"Forest", np.nan)], [(b"Water", np.nan)])
    assert CALIBRATION in changed


@pytest.mark.synthetic_hdf_layout
@pytest.mark.parametrize("after", [[(b"", np.nan)], [(b"Water", np.nan), (b"Forest", np.nan)]])
def test_empty_calibration_name_storage_can_expand(tmp_path, after):
    """Allow native string-capacity changes without changing numeric storage."""
    text, path, expected = fixture(tmp_path)
    narrow = [("Land Cover Name", "S1"), ("Base Manning's n Value", "f4")]
    with h5py.File(path, "r+") as hdf:
        hdf.create_dataset(CALIBRATION, data=np.array([(b"", np.nan)], dtype=narrow))
    captured = snapshot(text, path)
    expected["calibration_skeleton_dtype"] = captured["calibration_skeleton_dtype"]
    with h5py.File(path, "r+") as hdf:
        del hdf[CALIBRATION]
        hdf.create_dataset(CALIBRATION, data=np.array(after, dtype=CALIBRATION_DTYPE))
    changed, missing, evidence = validate(text, path, expected, time.time() - 1)
    assert not changed and not missing and evidence["inputs_preserved"]


@pytest.mark.synthetic_hdf_layout
@pytest.mark.parametrize(
    "dtype,row",
    [
        ([("Land Cover Name", "S32"), ("Base Manning's n Value", "f8")], (b"Forest", np.nan)),
        ([*CALIBRATION_DTYPE, ("Region", "f4")], (b"Forest", np.nan, np.nan)),
    ],
)
def test_empty_calibration_skeleton_cannot_change_schema(tmp_path, dtype, row):
    """Reject dtype changes or new region columns during skeleton expansion."""
    text, path, expected = fixture(tmp_path)
    with h5py.File(path, "r+") as hdf:
        hdf.create_dataset(CALIBRATION, data=np.array([(b"", np.nan)], dtype=CALIBRATION_DTYPE))
    captured = snapshot(text, path)
    expected["calibration_skeleton_dtype"] = captured["calibration_skeleton_dtype"]
    with h5py.File(path, "r+") as hdf:
        del hdf[CALIBRATION]
        hdf.create_dataset(CALIBRATION, data=np.array([row], dtype=dtype))
    changed, _, _ = validate(text, path, expected, time.time() - 1)
    assert CALIBRATION in changed


# Incoming "Calibration Table" of the public BaldEagleCrkMulti2D example, geometry g09.
G09_DTYPE = [*CALIBRATION_DTYPE, ("Main Channel", "f4")]
G09_ROWS = [
    (b"", np.nan, np.nan),
    (b"NoData", 0.06, 0.04),
    (b"Barren Land Rock/Sand/Clay", 0.04, 0.04),
    (b"Cultivated Crops", 0.06, 0.04),
    (b"Deciduous Forest", 0.1, 0.04),
    (b"Developed, High Intensity", 0.15, 0.04),
    (b"Developed, Low Intensity", 0.1, 0.04),
    (b"Developed, Medium Intensity", 0.08, 0.04),
    (b"Developed, Open Space", 0.04, 0.04),
    (b"Emergent Herbaceous Wetlands", 0.08, 0.04),
    (b"Evergreen Forest", 0.12, 0.04),
    (b"Grassland/Herbaceous", 0.045, 0.04),
    (b"Mixed Forest", 0.08, 0.04),
    (b"Open Water", 0.035, 0.04),
    (b"Pasture/Hay", 0.06, 0.04),
    (b"Shrub/Scrub", 0.08, 0.04),
    (b"Woody Wetlands", 0.12, 0.04),
]


def g09_rewrite():
    """Every accepted rewrite at once: no blank row, new order, sanitized names."""
    rows = [(name.replace(b"/", b"-"), base, region) for name, base, region in G09_ROWS[1:]]
    return rows[::-1] + [(b"Perennial Snow-Ice", np.nan, np.nan)]


@pytest.mark.synthetic_hdf_layout
def test_g09_calibration_rewrite_is_accepted_and_reported(tmp_path):
    """Accept a rewrite that keeps all base and regional overrides."""
    changed, missing, evidence = calibration_case(tmp_path, G09_ROWS, g09_rewrite(), G09_DTYPE)
    assert not changed and not missing
    assert evidence["inputs_preserved"] and evidence["products_complete"]
    assert evidence["calibration_table"] == {
        "status": "equivalent_rewrite",
        "blank_rows_dropped": 1,
        "rows_reordered": True,
        "renamed_classes": {
            "Barren Land Rock/Sand/Clay": "Barren Land Rock-Sand-Clay",
            "Grassland/Herbaceous": "Grassland-Herbaceous",
            "Pasture/Hay": "Pasture-Hay",
            "Shrub/Scrub": "Shrub-Scrub",
        },
        "added_empty_classes": ["Perennial Snow-Ice"],
        "issues": [],
    }


@pytest.mark.synthetic_hdf_layout
def test_g09_unchanged_calibration_is_reported_unchanged(tmp_path):
    changed, missing, evidence = calibration_case(tmp_path, G09_ROWS, G09_ROWS, G09_DTYPE)
    assert not changed and not missing
    assert evidence["calibration_table"]["status"] == "unchanged"


@pytest.mark.synthetic_hdf_layout
def test_blank_row_with_zero_is_not_an_override(tmp_path):
    """Geometry g01 of the same example stores 0 in the blank row."""
    before = [(b"", 0.0, np.nan), *G09_ROWS[1:]]
    changed, missing, _ = calibration_case(tmp_path, before, g09_rewrite(), G09_DTYPE)
    assert not changed and not missing


@pytest.mark.synthetic_hdf_layout
@pytest.mark.parametrize(
    "name,values,issue",
    [
        (b"Shrub-Scrub", (0.09, 0.04), "override changed: Shrub/Scrub [Base Manning's n Value]"),
        (b"Shrub-Scrub", (np.nan, 0.04), "override lost: Shrub/Scrub [Base Manning's n Value]"),
        (b"Shrub-Scrub", (0.08, 0.05), "override changed: Shrub/Scrub [Main Channel]"),
        (b"Shrub-Scrub", (0.08, np.nan), "override lost: Shrub/Scrub [Main Channel]"),
        (b"Shrub-Scrub", None, "class removed: Shrub/Scrub"),
        (b"Perennial Snow-Ice", (0.03, np.nan), "override added: Perennial Snow-Ice"),
        (b"Perennial Snow-Ice", (np.nan, 0.03), "override added: Perennial Snow-Ice"),
        (b"", (0.03, np.nan), "blank class name carries a numeric override"),
    ],
)
def test_g09_calibration_override_change_is_rejected(tmp_path, name, values, issue):
    """Reject each changed, lost or added override inside an accepted rewrite."""
    after = [row for row in g09_rewrite() if row[0] != name]
    if values is not None:
        after.append((name, *values))
    changed, _, evidence = calibration_case(tmp_path, G09_ROWS, after, G09_DTYPE)
    assert changed == [CALIBRATION]
    assert not evidence["inputs_preserved"]
    assert evidence["calibration_table"]["status"] == "overrides_changed"
    issues = evidence["calibration_table"]["issues"]
    assert len(issues) == 1 and issues[0].startswith(issue)


@pytest.mark.synthetic_hdf_layout
def test_gained_override_on_empty_class_is_rejected(tmp_path):
    """NaN to a number is a new override even when the class already exists."""
    before = [*G09_ROWS[:-1], (b"Woody Wetlands", np.nan, 0.04)]
    changed, _, evidence = calibration_case(tmp_path, before, G09_ROWS, G09_DTYPE)
    assert changed == [CALIBRATION]
    assert evidence["calibration_table"]["issues"][0].startswith("override added: Woody Wetlands")


@pytest.mark.synthetic_hdf_layout
def test_lost_region_column_is_rejected(tmp_path):
    text, path, expected = fixture(tmp_path)
    with h5py.File(path, "r+") as hdf:
        hdf.create_dataset(CALIBRATION, data=np.array(G09_ROWS, dtype=G09_DTYPE))
    captured = snapshot(text, path)
    expected.update(inputs=captured["inputs"], calibration_table=captured["calibration_table"])
    with h5py.File(path, "r+") as hdf:
        del hdf[CALIBRATION]
        hdf.create_dataset(
            CALIBRATION, data=np.array([row[:2] for row in G09_ROWS], dtype=CALIBRATION_DTYPE)
        )
    changed, _, evidence = validate(text, path, expected, time.time() - 1)
    assert changed == [CALIBRATION]
    assert evidence["calibration_table"]["issues"] == ["table columns changed"]


@pytest.mark.synthetic_hdf_layout
def test_g09_deleted_calibration_table_is_incomplete(tmp_path):
    """A table that disappears cannot pass as complete products."""
    changed, missing, evidence = calibration_case(tmp_path, G09_ROWS, None, G09_DTYPE)
    assert changed == missing == [CALIBRATION]
    assert not evidence["inputs_preserved"] and not evidence["products_complete"]


@pytest.mark.synthetic_hdf_layout
@pytest.mark.parametrize("second", [0.08, 0.05, np.nan])
def test_classes_colliding_after_sanitizing_are_not_merged(tmp_path, second):
    """Two names that sanitize to one class need exact names, whatever their values."""
    before = [(b"Shrub/Scrub", 0.08), (b"Shrub-Scrub", second)]
    (tmp_path / "merged").mkdir()
    changed, _, _ = calibration_case(tmp_path / "merged", before, [(b"Shrub-Scrub", 0.08)])
    assert changed == [CALIBRATION]
    (tmp_path / "both").mkdir()
    changed, _, _ = calibration_case(
        tmp_path / "both", before, [(b"Shrub-Scrub", 0.08), (b"Shrub-Scrub", second)]
    )
    assert changed == [CALIBRATION]
    (tmp_path / "kept").mkdir()
    changed, _, evidence = calibration_case(tmp_path / "kept", before, before[::-1])
    assert not changed
    assert evidence["calibration_table"]["ambiguous_sanitized_names"]


def structure_text():
    """Authored 2D area plus an SA/2D connection: outside the qualified contract."""
    return (
        "Geom Title=Synthetic\nStorage Area=Synthetic,0,0\nStorage Area Surface Line= 4\n"
        + "\n".join(f"{x:16.6f}{y:16.6f}" for x, y in [(0, 0), (1, 0), (1, 1), (0, 0)])
        + "\nStorage Area Is2D=-1\nStorage Area 2D Points= 1\n"
        + f"{0.2:16.6f}{0.2:16.6f}\nConnection=Dam,0,0\n"
    )


def structure_calibration_case(tmp_path, before, after, dtype):
    """Snapshot and validate a structure geometry around a replaced table."""
    text = tmp_path / "Synthetic.g01"
    text.write_text(structure_text())
    path = text.with_suffix(".g01.hdf")
    with h5py.File(path, "w") as hdf:
        hdf.create_group("Geometry")
        if before is not None:
            hdf.create_dataset(CALIBRATION, data=np.array(before, dtype=dtype))
    expected = snapshot(text, path, require_complete_products=False)
    with h5py.File(path, "r+") as hdf:
        if before is not None:
            del hdf[CALIBRATION]
        if after is not None:
            hdf.create_dataset(CALIBRATION, data=np.array(after, dtype=dtype))
    changed, missing, evidence = validate(text, path, expected, time.time() - 1)
    # The calibration comparison never qualifies or fails the rest of the contract.
    assert not changed and not missing
    assert evidence["status"] == "not_qualified_for_structures"
    assert evidence["inputs_preserved"] is None and not evidence["products_complete"]
    return evidence


def g09_native_701_rewrite():
    """HEC-RAS 7.0.1 output for g09: classes with a slash lose both overrides."""
    return [
        (name.replace(b"/", b"-"), np.nan, np.nan) if b"/" in name else (name, base, region)
        for name, base, region in G09_ROWS[1:]
    ] + [(b"Main Channel", np.nan, np.nan)]


@pytest.mark.synthetic_hdf_layout
def test_lost_override_with_2d_structures_is_reported(tmp_path):
    evidence = structure_calibration_case(
        tmp_path, G09_ROWS, g09_native_701_rewrite(), G09_DTYPE
    )
    table = evidence["calibration_table"]
    assert table["status"] == "overrides_changed"
    assert {issue.split(" 0.")[0] for issue in table["issues"]} == {
        f"override lost: {name} [{column}]"
        for name in (
            "Barren Land Rock/Sand/Clay", "Grassland/Herbaceous", "Pasture/Hay", "Shrub/Scrub",
        )
        for column in ("Base Manning's n Value", "Main Channel")
    }
    assert len(table["issues"]) == 8


@pytest.mark.synthetic_hdf_layout
@pytest.mark.parametrize(
    "after,status", [(g09_rewrite(), "equivalent_rewrite"), (G09_ROWS, "unchanged")]
)
def test_preserved_overrides_with_2d_structures_have_no_issues(tmp_path, after, status):
    table = structure_calibration_case(tmp_path, G09_ROWS, after, G09_DTYPE)["calibration_table"]
    assert table["status"] == status and table["issues"] == []


@pytest.mark.synthetic_hdf_layout
def test_deleted_calibration_table_with_2d_structures_names_each_class(tmp_path):
    table = structure_calibration_case(tmp_path, G09_ROWS, None, G09_DTYPE)["calibration_table"]
    assert table["status"] == "table_missing"
    assert table["issues"][0] == "calibration table is missing"
    assert "class removed: Shrub/Scrub" in table["issues"]
    assert len(table["issues"]) == len(G09_ROWS)


@pytest.mark.synthetic_hdf_layout
@pytest.mark.parametrize("before", [None, [(b"", np.nan)]])
def test_no_calibration_override_with_2d_structures_adds_no_evidence(tmp_path, before):
    """Neither an absent table nor a blank skeleton has an override to lose."""
    after = [(b"Forest", np.nan)]
    evidence = structure_calibration_case(tmp_path, before, after, CALIBRATION_DTYPE)
    assert "calibration_table" not in evidence


@pytest.mark.synthetic_hdf_layout
def test_unreadable_hdf_with_2d_structures_is_not_compared(tmp_path):
    text = tmp_path / "Synthetic.g01"
    text.write_text(structure_text())
    path = text.with_suffix(".g01.hdf")
    with h5py.File(path, "w") as hdf:
        hdf.create_dataset(CALIBRATION, data=np.array(G09_ROWS, dtype=G09_DTYPE))
    expected = snapshot(text, path, require_complete_products=False)
    path.write_bytes(b"not an HDF file")
    _, _, evidence = validate(text, path, expected, time.time() - 1)
    assert evidence["calibration_table"]["status"] == "not_compared"


@pytest.mark.parametrize("reverse", [False, True])
def test_native_perimeter_requires_exact_fixed_width_serialization(reverse):
    from ras_commander.geom._preprocess_contract import _perimeter_serialization_matches
    from ras_commander.geom.GeomStorage import GeomStorage
    from ras_commander.geom.GeomParser import GeomParser

    native = np.array(
        [
            [1762812.6010300105, 13948229.492235743],
            [1762912.6010300105, 13948229.492235743],
            [1762912.6010300105, 13948329.492235743],
            [1762812.6010300105, 13948229.492235743],
        ]
    )
    text = np.array(
        [
            v
            for line in GeomStorage._format_surface_line_lines(native)
            for v in GeomParser.parse_fixed_width(line, 16)
        ]
    ).reshape(-1, 2)
    assert not np.array_equal(native, text)
    assert _perimeter_serialization_matches(native, text[::-1] if reverse else text)
    moved = native.copy()
    moved[1, 0] += 1e-5
    assert not _perimeter_serialization_matches(moved, text)


@pytest.mark.synthetic_hdf_layout
@pytest.mark.parametrize("edit", ["move", "drop", "reorder"])
def test_bound_native_perimeter_refuses_vertex_edits(tmp_path, edit):
    text, path, expected = fixture(tmp_path)
    ring = np.insert(expected["perimeters"]["Synthetic"], 1, [0.5, 0.], axis=0)
    expected["native_perimeters"] = {"Synthetic": ring}
    with h5py.File(path, "r+") as h:
        h[f"{AREA}/Synthetic"].create_dataset("Perimeter", data=ring)
    changed, missing, evidence = validate(text, path, expected, time.time() - 1)
    assert not changed and not missing
    assert (
        evidence["areas"]["Synthetic"]["perimeter_binding"]
        == "exact_fixed_width_serialization"
    )
    with h5py.File(path, "r+") as h:
        area = h[f"{AREA}/Synthetic"]
        if edit == "move":
            area["Perimeter"][2, 0] += 1e-9
        elif edit == "drop":
            del area["Perimeter"]
            area["Perimeter"] = np.delete(ring, 1, axis=0)
        else:
            area["Perimeter"][...] = ring[[0, 2, 1, 3, 4]]
    changed, _, _ = validate(text, path, expected, time.time() - 1)
    assert any("bound native perimeter changed" in issue for issue in changed)


@pytest.mark.synthetic_hdf_layout
@pytest.mark.parametrize("rewrite", [False, True], ids=["stored-ring", "rewritten-ring"])
def test_locked_faces_allow_inward_text_rounding(tmp_path, rewrite):
    from ras_commander import GeomStorage

    text, path, original = fixture(tmp_path)
    with h5py.File(path, "r+") as hdf:
        hdf["Geometry"].attrs["Title"] = b"Synthetic"
        hdf[f"{AREA}/Synthetic/Perimeter"] = original["perimeters"]["Synthetic"]
    # Move the bottom right corner inward by half a millionth of a model unit.
    text.write_text(text.read_text().replace(f"{1.:16.6f}", f"{1. - 5e-7:16.7f}", 1))
    unlocked = snapshot(text, path)
    changed, missing, _ = validate(text, path, unlocked, time.time() - 1)
    assert not changed and any("face segments outside" in issue for issue in missing)

    GeomStorage.lock_2d_mesh(text)
    expected = snapshot(text, path)
    assert "Synthetic" not in expected["native_perimeters"]
    ring = expected["perimeters"]["Synthetic"]
    if rewrite:
        with h5py.File(path, "r+") as hdf:
            hdf[f"{AREA}/Synthetic/Perimeter"][...] = ring
    assert validate(text, path, expected, time.time() - 1)[:2] == ([], [])

    with h5py.File(path, "r+") as hdf:
        hdf[f"{AREA}/Synthetic/FacePoints Coordinate"][3] = ring[1] + [1e-5, 0.]
    changed, missing, _ = validate(text, path, expected, time.time() - 1)
    assert not changed and any("points outside" in issue for issue in missing)


@pytest.mark.synthetic_hdf_layout
@pytest.mark.parametrize("locked", [True, False], ids=["stored-centers", "rewritten-ring"])
def test_readiness_after_fixed_width_rewrite(tmp_path, locked):
    from ras_commander import GeomStorage

    text, path, _ = fixture(tmp_path)
    offset = np.array([1_000_000., 7_860_000.])
    with h5py.File(path, "r+") as hdf:
        group = hdf[AREA]
        area = group["Synthetic"]
        ring = group["Polygon Points"][()] + offset
        seeds = group["Cell Points"][()] + offset
        ring[1, 0] += 4.7e-9
        seeds[0, 0] += 4.9e-9
        write = GeomStorage._format_surface_line_lines
        text.write_text(
            "Geom Title=Synthetic\nStorage Area=Synthetic,0,0\nStorage Area Surface Line= 4\n"
            + "".join(write(ring.tolist())) + "Storage Area Is2D=-1\n"
            + ("2D Locked=-1\n" if locked else "")
            + "Storage Area 2D Points= 2\n" + "".join(write(seeds.tolist()))
        )
        area["Perimeter"] = ring[::-1]
        area["FacePoints Coordinate"][...] += offset
        area["Cells Center Coordinate"][...] += offset
        area["Cells Center Coordinate"][:2] = seeds
        group["Cell Points"][...] = seeds
        group["Polygon Points"][...] = ring.round(8)
    expected = snapshot(text, path)
    assert "Synthetic" in expected["native_perimeters"]
    with h5py.File(path, "r+") as hdf:
        group = hdf[AREA]
        area = group["Synthetic"]
        group["Cell Points"][...] = expected["seed_points"]["Synthetic"]
        if not locked:
            area["Cells Center Coordinate"][:2] = expected["seed_points"]["Synthetic"]
            area["Perimeter"][...] = expected["perimeters"]["Synthetic"]
    assert validate(text, path, expected, time.time() - 1)[:2] == ([], [])
    if not locked:
        with h5py.File(path, "r+") as hdf:
            hdf[f"{AREA}/Synthetic/FacePoints Coordinate"][3] = offset + [0.2, 0.8]
        changed, missing, _ = validate(text, path, expected, time.time() - 1)
        assert not changed and any("points outside" in issue for issue in missing)
    with h5py.File(path, "r+") as hdf:
        area = hdf[f"{AREA}/Synthetic"]
        if locked:
            area["Cells Center Coordinate"][0, 0] += 1e-5
        else:
            area["FacePoints Coordinate"][3] = offset + [0.5, 0.25]
            area["Perimeter"][1, 0] += 1e-5
    changed, missing, _ = validate(text, path, expected, time.time() - 1)
    if locked:
        assert any("interior centers differ" in issue for issue in missing)
    else:
        assert any("bound native perimeter changed" in issue for issue in changed)


def fixture(tmp_path):
    text = tmp_path / "Synthetic.g01"
    text.write_text(
        "Geom Title=Synthetic\nStorage Area=Synthetic,0,0\nStorage Area Surface Line= 4\n"
        + "\n".join(f"{x:16.6f}{y:16.6f}" for x, y in [(0, 0), (1, 0), (1, 1), (0, 0)])
        + "\nStorage Area Is2D=-1\nStorage Area 2D Points= 2\n"
        + f"{0.2:16.6f}{0.2:16.6f}{0.6:16.6f}{0.6:16.6f}\n"
    )
    path = text.with_suffix(".g01.hdf")
    with h5py.File(tmp_path / "Soils.hdf", "w") as soils:
        soils.attrs["LC Type"] = np.bytes_("InfiltrationSCSCurveNumber")
    with h5py.File(path, "w") as hdf:
        hdf.attrs["File Type"] = np.bytes_("HEC-RAS Geometry")
        hdf.attrs["File Version"] = np.bytes_("HEC-RAS 6.6")
        hdf.create_dataset("Projection", data=np.bytes_("synthetic projected CRS"))
        hdf.create_group("Geometry")
        hdf["Geometry"].attrs["Infiltration Filename"] = np.bytes_("Soils.hdf")
        hdf.create_dataset(
            f"{AREA}/Attributes",
            data=np.array(
                [(b"Synthetic", 2)], dtype=[("Name", "S16"), ("Cell Count", "i4")]
            ),
        )
        hdf.create_dataset(f"{AREA}/Cell Info", data=[[0, 2]])
        hdf.create_dataset(f"{AREA}/Cell Points", data=[[0.2, 0.2], [0.6, 0.6]])
        hdf.create_dataset(f"{AREA}/Polygon Info", data=[[0, 4, 0, 1]])
        hdf.create_dataset(
            f"{AREA}/Polygon Points", data=[[0, 0], [1, 0], [1, 1], [0, 0]]
        )
    expected = snapshot(text, path)
    # Test the compiled native product dimensions separately from text parser
    # checks, which have their own real-format regressions in GeomMesh.
    expected["areas"] = {"Synthetic": {"seed_count": 2}}
    products(path)
    return text, path, expected


def products(path):
    with h5py.File(path, "r+") as hdf:
        hdf.require_group("Geometry/GeomPreprocess").create_dataset(
            "Node Info", data=[1]
        )
        area = hdf.require_group(f"{AREA}/Synthetic")
        area.create_dataset(
            "Cells Center Coordinate", data=[[0.2, 0.2], [0.6, 0.6], [2.0, 2.0]]
        )
        area.create_dataset(
            "FacePoints Coordinate",
            data=np.array([[0, 0], [1, 0], [1, 1], [0.5, 0.25]], dtype=float),
        )
        area.create_dataset("Faces FacePoint Indexes", data=[[0, 1], [1, 2]])
        area.create_dataset("Faces Cell Indexes", data=[[0, 1], [1, 2]])
        for name, data in {
            "Cells Face and Orientation Info": [[0, 1], [1, 2], [3, 1]],
            "Cells Face and Orientation Values": [[0, 1], [0, -1], [1, 1], [1, -1]],
            "Cells FacePoint Indexes": [[0, 1, -1, -1], [0, 1, 2, -1], [1, 2, -1, -1]],
            "Faces NormalUnitVector and Length": [[0, -1, 1], [1, 0, 1]],
            "Faces Perimeter Info": [[0, 0], [0, 0]],
            "Faces Perimeter Values": np.empty((0, 2)),
            "FacePoints Cell Info": [[0, 2], [2, 3], [5, 2], [7, 0]],
            "FacePoints Cell Index Values": [0, 1, 0, 1, 2, 1, 2],
            "FacePoints Face and Orientation Info": [[0, 1], [1, 2], [3, 1], [4, 0]],
            "FacePoints Face and Orientation Values": [
                [0, -1],
                [0, 1],
                [1, -1],
                [1, 1],
            ],
            "FacePoints Is Perimeter": [0, 0, 0, 0],
        }.items():
            area.create_dataset(name, data=data)
        for name in CELL_PRODUCTS[:3]:
            area.create_dataset(name, data=np.ones(3))
        for name in FACE_PRODUCTS[2:]:
            area.create_dataset(name, data=np.ones(2))
        area.create_dataset(
            "Cells Volume Elevation Info", data=[[0, 2], [2, 2], [4, 0]]
        )
        area.create_dataset("Cells Volume Elevation Values", data=np.ones((4, 2)))
        area.create_dataset("Faces Area Elevation Info", data=[[0, 2], [2, 2]])
        area.create_dataset("Faces Area Elevation Values", data=np.ones((4, 4)))
        area.attrs["Infiltration Filename"] = np.bytes_("Soils.hdf")
        area.create_dataset("Infiltration/Cell Center Classifications", data=[1, 1])
        area.create_dataset("Infiltration/Face Center Classifications", data=[1, 1])
        area.create_dataset("Infiltration/Curve Number", data=[75.0, 75.0])
        area.create_dataset("Infiltration/Abstraction Ratio", data=[0.2, 0.2])
        area.create_dataset("Infiltration/Minimum Infiltration Rate", data=[0.0, 0.0])
        area.create_dataset("Infiltration/Properties", data=[1])


@pytest.mark.synthetic_hdf_layout
@pytest.mark.parametrize(
    "dataset,value",
    [
        ("Cells FacePoint Indexes", 999999),
        ("Cells Face and Orientation Info", 999999),
        ("FacePoints Coordinate", 999999),
        ("Faces Cell Indexes", 0),
        ("Cells Face and Orientation Values", 999999),
        ("FacePoints Cell Info", 999999),
        ("FacePoints Cell Index Values", 999999),
        ("FacePoints Face and Orientation Info", 999999),
        ("FacePoints Face and Orientation Values", 999999),
        ("Faces NormalUnitVector and Length", 0),
        ("Faces Perimeter Info", 999999),
        ("FacePoints Is Perimeter", 99),
    ],
)
def test_corrupt_required_topology_fails_completion(tmp_path, dataset, value):
    text, path, _ = fixture(tmp_path)
    expected = snapshot(text, path)
    assert validate(text, path, expected, time.time() - 1)[:2] == ([], [])
    with h5py.File(path, "r+") as hdf:
        hdf[f"{AREA}/Synthetic/{dataset}"][...] = value
    changed, missing, evidence = validate(text, path, expected, time.time() - 1)
    assert missing and not evidence["products_complete"]
    assert changed == []  # Regenerated products, rather than authored inputs.


@pytest.mark.synthetic_hdf_layout
@pytest.mark.parametrize(
    "dataset,index,value",
    [
        ("Cells Face and Orientation Info", (1, 0), 0),
        ("Cells Face and Orientation Values", (0, 1), -1),
        ("FacePoints Face and Orientation Values", (0, 1), 1),
        ("FacePoints Cell Index Values", 0, 2),
        ("Cells FacePoint Indexes", (0, 1), 2),
        ("Cells FacePoint Indexes", (0, 2), 0),
        ("Faces Cell Indexes", (0, 0), 2),
        ("Faces FacePoint Indexes", (0, 0), 2),
        ("FacePoints Coordinate", (0, 0), 0.1),
    ],
)
def test_in_domain_but_inconsistent_topology_fails(tmp_path, dataset, index, value):
    text, path, expected = fixture(tmp_path)
    with h5py.File(path, "r+") as hdf:
        hdf[f"{AREA}/Synthetic/{dataset}"][index] = value
    assert validate(text, path, expected, time.time() - 1)[1]


@pytest.mark.synthetic_hdf_layout
def test_fresh_child_topology_replaces_stale_parent_without_preserving_indexes(
    tmp_path,
):
    text, path, _ = fixture(tmp_path)
    with h5py.File(path, "r+") as hdf:
        hdf[f"{AREA}/Synthetic/Cells FacePoint Indexes"][...] = 999999
        hdf[f"{AREA}/Synthetic/Cells Face and Orientation Info"][...] = 999999
    expected = snapshot(text, path)
    assert validate(text, path, expected, time.time() - 1)[1]
    with h5py.File(path, "r+") as hdf:
        del hdf[f"{AREA}/Synthetic"]
        del hdf["Geometry/GeomPreprocess"]
    products(path)
    assert validate(text, path, expected, time.time() - 1)[:2] == ([], [])


@pytest.mark.synthetic_hdf_layout
@pytest.mark.parametrize(
    "dataset", ["FacePoints Coordinate", "Cells Center Coordinate"]
)
def test_coherent_translation_is_not_current_authored_mesh(tmp_path, dataset):
    text, path, expected = fixture(tmp_path)
    with h5py.File(path, "r+") as hdf:
        obj = hdf[f"{AREA}/Synthetic/{dataset}"]
        obj[...] = obj[()] + 1_000_000
    changed, missing, evidence = validate(text, path, expected, time.time() - 1)
    assert not changed and missing
    assert not evidence["products_complete"]


@pytest.mark.synthetic_hdf_layout
def test_centers_require_native_precision_but_ghosts_are_not_seeds(tmp_path):
    text, path, expected = fixture(tmp_path)
    with h5py.File(path, "r+") as hdf:
        obj = hdf[f"{AREA}/Synthetic/Cells Center Coordinate"]
        obj[2] = [-100, -100]  # Ghost centers can lie outside the perimeter.
    assert validate(text, path, expected, time.time() - 1)[:2] == ([], [])
    with h5py.File(path, "r+") as hdf:
        obj = hdf[f"{AREA}/Synthetic/Cells Center Coordinate"]
        obj[0, 0] = np.nextafter(obj[0, 0], np.inf)
    # One ULP is native HEC-RAS rounding (see the Weise_2D regression below).
    assert validate(text, path, expected, time.time() - 1)[:2] == ([], [])
    with h5py.File(path, "r+") as hdf:
        obj = hdf[f"{AREA}/Synthetic/Cells Center Coordinate"]
        obj[0, 0] = obj[0, 0] + 3 * np.spacing(1.0)
    assert any(
        "interior centers" in v
        for v in validate(text, path, expected, time.time() - 1)[1]
    )


@pytest.mark.synthetic_hdf_layout
@pytest.mark.parametrize("direction", [-np.inf, np.inf])
def test_current_native_seed_mirror_allows_one_ulp_decimal_parsing(tmp_path, direction):
    text, path, expected = fixture(tmp_path)
    with h5py.File(path, "r+") as hdf:
        current = hdf[f"{AREA}/Cell Points"][()]
        current[0, 0] = np.nextafter(current[0, 0], direction)
        hdf[f"{AREA}/Cell Points"][...] = current
        hdf[f"{AREA}/Synthetic/Cells Center Coordinate"][:2] = current
    assert validate(text, path, expected, time.time() - 1)[:2] == ([], [])


@pytest.mark.synthetic_hdf_layout(
    "1000000.0",
    "two_ulps",
)
@pytest.mark.parametrize("value", [np.nan, np.inf, 1_000_000.0, "two_ulps"])
def test_current_native_seed_and_center_displacement_is_not_waived(tmp_path, value):
    text, path, expected = fixture(tmp_path)
    with h5py.File(path, "r+") as hdf:
        current = hdf[f"{AREA}/Cell Points"][()]
        current[0, 0] = (
            np.nextafter(np.nextafter(current[0, 0], np.inf), np.inf)
            if value == "two_ulps"
            else value
        )
        hdf[f"{AREA}/Cell Points"][...] = current
        hdf[f"{AREA}/Synthetic/Cells Center Coordinate"][:2] = current
    changed, _, evidence = validate(text, path, expected, time.time() - 1)
    assert any("authored computation points changed" in issue for issue in changed)
    assert not evidence["inputs_preserved"]


@pytest.mark.synthetic_hdf_layout
def test_regenerated_seed_mirror_replaces_stale_parent_coordinates(tmp_path):
    text, path, expected = fixture(tmp_path)
    with h5py.File(path, "r+") as hdf:
        hdf[f"{AREA}/Cell Points"][...] = [[99.0, 99.0], [98.0, 98.0]]
    expected = snapshot(text, path)
    with h5py.File(path, "r+") as hdf:
        hdf[f"{AREA}/Cell Points"][...] = [[0.2, 0.2], [0.6, 0.6]]
    assert validate(text, path, expected, time.time() - 1)[:2] == ([], [])


@pytest.mark.synthetic_hdf_layout
def test_face_perimeter_roundoff_and_concave_ring(tmp_path):
    from ras_commander.geom._preprocess_contract import _mesh_binding_issues

    _, path, expected = fixture(tmp_path)
    with h5py.File(path, "r+") as hdf:
        area = hdf[f"{AREA}/Synthetic"]
        points = area["FacePoints Coordinate"]
        ring = np.array([[0.0, 0.0], [1.0, 0.0], [1.0, 1.0], [0.0, 1.0]])
        points[0] = [0.0, -np.spacing(1.0)]
        assert not _mesh_binding_issues(
            area, expected["seed_points"]["Synthetic"], ring
        )
        points[0] = [0.0, -16 * np.spacing(1.0)]
        assert _mesh_binding_issues(area, expected["seed_points"]["Synthetic"], ring)
        points[...] = [[0.0, 0.0], [1.0, 0.0], [1.0, 1.0], [0.5, 0.75]]
        concave = np.array(
            [[0.0, 0.0], [1.0, 0.0], [1.0, 1.0], [0.5, 0.25], [0.0, 1.0]]
        )
        for current in (concave, concave[::-1]):
            assert _mesh_binding_issues(
                area, expected["seed_points"]["Synthetic"], current
            )


@pytest.mark.synthetic_hdf_layout
@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("bend", [False, True])
@pytest.mark.parametrize("offset", [(0.0, 0.0), (1_000_000.0, 10_000_000.0)])
def test_native_concave_face_uses_intermediates_not_endpoint_chord(
    tmp_path, reverse, bend, offset
):
    from ras_commander.geom._preprocess_contract import _mesh_binding_issues

    _, path, expected = fixture(tmp_path)
    ring = np.array([(0, 0), (1, 0), (0.8, 0.5), (1, 1), (0, 1), (0, 0)])
    with h5py.File(path, "r+") as hdf:
        area = hdf[f"{AREA}/Synthetic"]
        if bend:
            del area["Faces Perimeter Values"]
            area.create_dataset("Faces Perimeter Values", data=[[0.8, 0.5]])
            area["Faces Perimeter Info"][...] = [[0, 0], [0, 1]]
        ring += offset
        for name in (
            "Cells Center Coordinate",
            "FacePoints Coordinate",
            "Faces Perimeter Values",
        ):
            area[name][...] = area[name][()] + offset
        issues = _mesh_binding_issues(
            area,
            expected["seed_points"]["Synthetic"] + offset,
            ring[::-1] if reverse else ring,
        )
    assert bool(issues) is (not bend)
    if not bend:
        assert any("face segments outside" in issue for issue in issues)


@pytest.mark.synthetic_hdf_layout
@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("bend", [False, True])
@pytest.mark.parametrize("offset", [(0.0, 0.0), (-1_000_000.0, 10_000_000.0)])
def test_native_faces_honor_keyhole_ring_and_ghosts(tmp_path, reverse, bend, offset):
    from ras_commander.geom._preprocess_contract import _mesh_binding_issues

    _, path, expected = fixture(tmp_path)
    ring = np.array(
        [
            (0, 0),
            (1, 0),
            (1, 1),
            (0, 1),
            (0, 0),
            (0.4, 0.3),
            (0.4, 0.5),
            (0.6, 0.5),
            (0.6, 0.3),
            (0.4, 0.3),
            (0, 0),
        ]
    )
    with h5py.File(path, "r+") as hdf:
        area = hdf[f"{AREA}/Synthetic"]
        area["FacePoints Coordinate"][...] = [
            [0.2, 0.4],
            [0.8, 0.4],
            [0.8, 0.8],
            [0.1, 0.1],
        ]
        area["Cells Center Coordinate"][2] = [100.0, 100.0]
        if bend:
            del area["Faces Perimeter Values"]
            area.create_dataset("Faces Perimeter Values", data=[[0.4, 0.3], [0.6, 0.3]])
            area["Faces Perimeter Info"][...] = [[0, 2], [2, 0]]
        ring += offset
        for name in (
            "Cells Center Coordinate",
            "FacePoints Coordinate",
            "Faces Perimeter Values",
        ):
            area[name][...] = area[name][()] + offset
        issues = _mesh_binding_issues(
            area,
            expected["seed_points"]["Synthetic"] + offset,
            ring[::-1] if reverse else ring,
        )
    assert bool(issues) is (not bend)


@pytest.mark.synthetic_hdf_layout
@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("sign", [1, -1])
def test_slanted_offset_boundary_binding_is_read_only(tmp_path, reverse, sign):
    from ras_commander.geom._preprocess_contract import _mesh_binding_issues

    _, path, _ = fixture(tmp_path)
    ring = sign * (
        np.array([(0.0, 0.0), (5670.0, 216.0), (2472.0, 3239.0), (0.0, 6000.0)])
        + [1_000_000.0, 10_000_000.0]
    )
    if reverse:
        ring = ring[::-1].copy()
    ring = np.vstack([ring, ring[0]])
    seeds = np.array([ring[:4].mean(axis=0)])
    with h5py.File(path, "r+") as hdf:
        area = hdf[f"{AREA}/Synthetic"]
        replacements = {
            "Cells Center Coordinate": seeds,
            "Cells FacePoint Indexes": [[0, 1, 2, 3]],
            "FacePoints Coordinate": ring[:4],
            "Faces FacePoint Indexes": [[0, 1], [1, 2], [2, 3], [3, 0]],
            "Faces Perimeter Info": [[0, 1], [1, 1], [2, 1], [3, 1]],
            "Faces Perimeter Values": (ring[:4] + np.roll(ring[:4], -1, axis=0)) / 2,
        }
        for name, data in replacements.items():
            del area[name]
            area.create_dataset(name, data=data)
    before = hashlib.sha256(path.read_bytes()).hexdigest()
    original_ring, original_seeds = ring.copy(), seeds.copy()
    with h5py.File(path, "r") as hdf:
        assert not _mesh_binding_issues(hdf[f"{AREA}/Synthetic"], seeds, ring)
    assert np.array_equal(ring, original_ring)
    assert np.array_equal(seeds, original_seeds)
    assert hashlib.sha256(path.read_bytes()).hexdigest() == before


@pytest.mark.synthetic_hdf_layout
@pytest.mark.parametrize("offset", [(0.0, 0.0), (1_000_000.0, 10_000_000.0)])
@pytest.mark.parametrize("ulps", [4, 8, 16])
@pytest.mark.parametrize("target", ["endpoint", "intermediate", "seed"])
def test_local_binding_preserves_world_ulp_limit(tmp_path, offset, ulps, target):
    from ras_commander.geom._preprocess_contract import _mesh_binding_issues

    _, path, expected = fixture(tmp_path)
    ring = np.array([(0.0, 0.0), (1.0, 0.0), (1.0, 1.0), (0.0, 1.0)]) + offset
    seeds = expected["seed_points"]["Synthetic"] + offset
    spacing = np.spacing(max(1.0, float(np.max(np.abs(ring)))))
    with h5py.File(path, "r+") as hdf:
        area = hdf[f"{AREA}/Synthetic"]
        area["Cells Center Coordinate"][...] = (
            area["Cells Center Coordinate"][()] + offset
        )
        area["FacePoints Coordinate"][...] = area["FacePoints Coordinate"][()] + offset
        if target == "endpoint":
            area["FacePoints Coordinate"][0] = [offset[0], offset[1] - ulps * spacing]
        elif target == "intermediate":
            del area["Faces Perimeter Values"]
            area.create_dataset(
                "Faces Perimeter Values",
                data=[[offset[0] + 0.5, offset[1] - ulps * spacing]],
            )
            area["Faces Perimeter Info"][...] = [[0, 1], [1, 0]]
        else:
            area["Cells Center Coordinate"][0] = seeds[0] + [ulps * spacing, 0.0]
        issues = _mesh_binding_issues(area, seeds, ring)
    assert bool(issues) is (target == "seed" or ulps > 8)
    if target == "seed":
        assert any("interior centers differ" in issue for issue in issues)


@pytest.mark.synthetic_hdf_layout
@pytest.mark.parametrize("scale", [16.45, 2_060_000.0])
@pytest.mark.parametrize("ulps,ok", [(1, True), (2, True), (3, False)])
def test_interior_centers_allow_native_one_ulp_rounding(tmp_path, scale, ulps, ok):
    """HEC-RAS writes centers within 1 ULP (at area magnitude) of Cell Points.

    Regression: the public Weise_2D example (SI flume, x up to 16.45 m) has
    1,977 centers 1 ULP of 16.45 away from their seeds in its HEC-RAS 6.6 file
    and in a HEC-RAS 7.0.1 regeneration; exact equality rejected valid output.
    """
    from ras_commander.geom._preprocess_contract import _mesh_binding_issues

    _, path, expected = fixture(tmp_path)
    ring = np.array([(0.0, 0.0), (1.0, 0.0), (1.0, 1.0), (0.0, 1.0)]) * scale
    seeds = expected["seed_points"]["Synthetic"] * scale
    step = np.spacing(max(1.0, float(np.max(np.abs(seeds)))))
    with h5py.File(path, "r+") as hdf:
        area = hdf[f"{AREA}/Synthetic"]
        centers = area["Cells Center Coordinate"][()] * scale
        centers[: len(seeds)] = seeds
        centers[0] = seeds[0] + [ulps * step, -ulps * step]
        area["Cells Center Coordinate"][...] = centers
        area["FacePoints Coordinate"][...] = area["FacePoints Coordinate"][()] * scale
        if "Faces Perimeter Values" in area and area["Faces Perimeter Values"].size:
            area["Faces Perimeter Values"][...] = area["Faces Perimeter Values"][()] * scale
        issues = _mesh_binding_issues(area, seeds, ring)
    centre_issue = any("interior centers differ" in issue for issue in issues)
    assert centre_issue is (not ok), issues


@pytest.mark.synthetic_hdf_layout
def test_exterior_native_intermediate_vertex_fails_complete_contract(tmp_path):
    text, path, expected = fixture(tmp_path)
    with h5py.File(path, "r+") as hdf:
        area = hdf[f"{AREA}/Synthetic"]
        del area["Faces Perimeter Values"]
        area.create_dataset("Faces Perimeter Values", data=[[1_000_000.0, 1_000_000.0]])
        area["Faces Perimeter Info"][...] = [[0, 0], [0, 1]]
    changed, missing, evidence = validate(text, path, expected, time.time() - 1)
    assert not changed and any(
        "Faces Perimeter Values: points outside" in issue for issue in missing
    )
    assert not evidence["products_complete"]


def replace_face_perimeter_values(path, shape, counts=(0, 0)):
    with h5py.File(path, "r+") as hdf:
        area = hdf[f"{AREA}/Synthetic"]
        del area["Faces Perimeter Values"]
        area.create_dataset("Faces Perimeter Values", data=np.empty(shape))
        area["Faces Perimeter Info"][...] = [[0, counts[0]], [counts[0], counts[1]]]


@pytest.mark.synthetic_hdf_layout
def test_native_7x_empty_face_perimeter_values_without_intermediates(tmp_path):
    # HEC-RAS 7.0.1 writes (0, 0) when no face has intermediate points.
    text, path, expected = fixture(tmp_path)
    replace_face_perimeter_values(path, (0, 0))
    changed, missing, evidence = validate(text, path, expected, time.time() - 1)
    assert (changed, missing) == ([], [])
    assert evidence["products_complete"]


@pytest.mark.synthetic_hdf_layout
@pytest.mark.parametrize(
    "shape,counts",
    [((0, 0), (0, 1)), ((0, 2), (1, 0)), ((0,), (0, 0)), ((0, 3), (0, 0)), ((1, 0), (0, 0))],
)
def test_malformed_face_perimeter_values_still_fail(tmp_path, shape, counts):
    text, path, expected = fixture(tmp_path)
    replace_face_perimeter_values(path, shape, counts)
    changed, missing, evidence = validate(text, path, expected, time.time() - 1)
    assert not changed and any("Faces Perimeter" in issue for issue in missing)
    assert not evidence["products_complete"]


def manning_region(text, path, outside=True):
    origin = 2.0 if outside else 0.1
    coordinates = np.array(
        [
            (origin, origin),
            (origin + 0.2, origin),
            (origin + 0.2, origin + 0.1),
            (origin, origin),
        ]
    )
    with text.open("a") as stream:
        stream.write(
            "LCMann Region Name=Override\nLCMann Region Table=1\nOpen Water,0.04\nLCMann Region Polygon=4\n"
        )
        stream.write("".join(f"{x:16.6f}{y:16.6f}" for x, y in coordinates) + "\n")
    group = "Geometry/Land Cover (Manning's n)"
    with h5py.File(path, "r+") as hdf:
        hdf.create_dataset(
            group + "/Attributes",
            data=np.array(
                [(b"Override", b"" if outside else b"Synthetic")],
                dtype=[("Name", "S16"), ("2D Area Name", "S16")],
            ),
        )
        hdf.create_dataset(group + "/Polygon Info", data=[[0, 4, 0, 1]])
        hdf.create_dataset(group + "/Polygon Parts", data=[[0, 4]])
        hdf.create_dataset(group + "/Polygon Points", data=coordinates)
    return snapshot(text, path)


@pytest.mark.synthetic_hdf_layout
def test_disjoint_manning_polygon_preserved_without_inapplicable_mappings(tmp_path):
    text, path, _ = fixture(tmp_path)
    expected = manning_region(text, path)
    changed, missing, evidence = validate(text, path, expected, time.time() - 1)
    assert changed == missing == []
    assert evidence["manning_region_interactions"] == [
        {"name": "Override", "areas": [], "reason": "outside_current_mesh"}
    ]


@pytest.mark.synthetic_hdf_layout
def test_intersecting_manning_polygon_still_requires_mappings(tmp_path):
    text, path, _ = fixture(tmp_path)
    expected = manning_region(text, path, outside=False)
    changed, missing, _ = validate(text, path, expected, time.time() - 1)
    assert changed == []
    assert all(
        any(name in issue for issue in missing)
        for name in ["External Faces", "Internal Faces", "Internal Cells"]
    )


@pytest.mark.synthetic_hdf_layout
def test_disjoint_manning_polygon_change_is_not_waived(tmp_path):
    text, path, _ = fixture(tmp_path)
    expected = manning_region(text, path)
    with h5py.File(path, "r+") as hdf:
        hdf["Geometry/Land Cover (Manning's n)/Polygon Points"][0, 0] += 0.01
    assert any(
        "authored identity or coordinates changed" in issue
        for issue in validate(text, path, expected, time.time() - 1)[0]
    )


@pytest.mark.synthetic_hdf_layout
def test_disjoint_region_does_not_accept_stale_attachment_indexes(tmp_path):
    text, path, _ = fixture(tmp_path)
    expected = manning_region(text, path)
    with h5py.File(path, "r+") as hdf:
        hdf.create_dataset(
            "Geometry/Land Cover (Manning's n)/Internal Cells",
            data=np.array(
                [(0, 999)], dtype=[("Region ID", "i4"), ("Cell Index", "i4")]
            ),
        )
    assert any(
        "indexes outside current mesh" in issue
        for issue in validate(text, path, expected, time.time() - 1)[1]
    )


@pytest.mark.synthetic_hdf_layout
def test_table_name_without_polygon_has_no_attachment_requirement(tmp_path):
    text, path, _ = fixture(tmp_path)
    with text.open("a") as stream:
        stream.write(
            "LCMann Region Name=TableOnly\nLCMann Region Table=1\nOpen Water,0.04\n"
        )
    expected = snapshot(text, path)
    assert expected["manning_regions"] == []
    assert validate(text, path, expected, time.time() - 1)[:2] == ([], [])


@pytest.mark.synthetic_hdf_layout
def test_disjoint_region_rejects_even_in_bounds_stale_attachment(tmp_path):
    text, path, _ = fixture(tmp_path)
    expected = manning_region(text, path)
    with h5py.File(path, "r+") as hdf:
        group = hdf["Geometry/Land Cover (Manning's n)"]
        attrs = group["Attributes"][()]
        attrs["2D Area Name"] = b"Synthetic"
        group["Attributes"][:] = attrs
        group.create_dataset(
            "Internal Cells",
            data=np.array([(0, 0)], dtype=[("Region ID", "i4"), ("Cell Index", "i4")]),
        )
    assert any(
        "outside authored region interaction" in issue
        for issue in validate(text, path, expected, time.time() - 1)[1]
    )


def test_disjoint_proof_requires_complete_perimeter_inventory(tmp_path, monkeypatch):
    from ras_commander import GeomStorage

    text, path, _ = fixture(tmp_path)
    manning_region(text, path)
    areas = GeomStorage.get_storage_area_polygons(text, exclude_2d=False)
    monkeypatch.setattr(
        GeomStorage, "get_storage_area_polygons", lambda *args, **kwargs: areas.iloc[:0]
    )
    with pytest.raises(ValueError, match="incomplete current 2D perimeter inventory"):
        snapshot(text, path)


@pytest.mark.synthetic_hdf_layout
def test_polygon_part_topology_is_preserved(tmp_path):
    text, path, _ = fixture(tmp_path)
    expected = manning_region(text, path)
    with h5py.File(path, "r+") as hdf:
        hdf["Geometry/Land Cover (Manning's n)/Polygon Parts"][0, 1] = 3
    assert any(
        "polygon part ranges" in issue
        for issue in validate(text, path, expected, time.time() - 1)[0]
    )


@pytest.mark.synthetic_hdf_layout
def test_current_explicit_bc_type_survives_reclassification(tmp_path):
    text, path, _ = fixture(tmp_path)
    points = np.array([[0.0, 0.0], [0.2, 0.2]])
    with text.open("a") as stream:
        stream.write(
            "BC Line Name=Outlet\nBC Line Arc=2\n"
            + "".join(f"{x:16.6f}{y:16.6f}" for x, y in points)
            + "\n"
        )
    with h5py.File(path, "r+") as hdf:
        group = hdf.create_group("Geometry/Boundary Condition Lines")
        group.create_dataset(
            "Attributes",
            data=np.array(
                [(b"Outlet", b"Synthetic", b"External")],
                dtype=[("Name", "S16"), ("SA-2D", "S16"), ("Type", "S16")],
            ),
        )
        group.create_dataset("Polyline Info", data=[[0, 2, 0, 1]])
        group.create_dataset("Polyline Points", data=points)
    expected = snapshot(text, path)
    assert (
        expected["feature_geometry"]["Geometry/Boundary Condition Lines"][0]["bc_type"]
        == b"External"
    )
    with h5py.File(path, "r+") as hdf:
        attrs = hdf["Geometry/Boundary Condition Lines/Attributes"][()]
        attrs["Type"] = b"Internal"
        hdf["Geometry/Boundary Condition Lines/Attributes"][:] = attrs
    assert any(
        "authored BC Type changed" in issue
        for issue in validate(text, path, expected, time.time() - 1)[0]
    )
    with h5py.File(path, "r+") as hdf:
        attrs = hdf["Geometry/Boundary Condition Lines/Attributes"][()]
        attrs["Name"] = b"ParentOnly"
        hdf["Geometry/Boundary Condition Lines/Attributes"][:] = attrs
    fresh_expected = snapshot(text, path)
    assert (
        "bc_type"
        not in fresh_expected["feature_geometry"]["Geometry/Boundary Condition Lines"][
            0
        ]
    )


@pytest.mark.synthetic_hdf_layout
@pytest.mark.parametrize(
    "name",
    ["Curve Number", "Abstraction Ratio", "Minimum Infiltration Rate", "Properties"],
)
def test_associated_method_requires_every_infiltration_product(tmp_path, name):
    text, path, expected = fixture(tmp_path)
    with h5py.File(path, "r+") as hdf:
        del hdf[f"{AREA}/Synthetic/Infiltration/{name}"]
    assert any(
        name in error for error in validate(text, path, expected, time.time() - 1)[1]
    )


@pytest.mark.synthetic_hdf_layout
def test_control_products_include_interior_and_ghost_cells(tmp_path, monkeypatch):
    text, path, expected = fixture(tmp_path)
    changed, missing, evidence = validate(text, path, expected, time.time() - 1)
    assert changed == missing == []
    assert evidence["areas"]["Synthetic"] == {
        "interior_cells": 2,
        "total_cells": 3,
        "faces": 2,
    }


@pytest.mark.parametrize(
    "marker",
    [
        "Connection=Bridge,0,0",
        "SA/2D Area Conn=Bridge",
        "Bridge Culvert-",
        "IW Pilot Flow=0",
        "Lat Struct=Lateral",
        "Type RM Length L Ch R = 2,100,0,0,0",
        "Type RM Length L Ch R = unknown,100",
    ],
)
def test_authored_structure_unknown_product_schema_fails_before_mutation(
    tmp_path, marker
):
    text, path, _ = fixture(tmp_path)
    original = path.read_bytes()
    with text.open("a") as stream:
        stream.write(marker + "\n")
    with pytest.raises(
        NotImplementedError, match="GEOMETRY_PRODUCTS_SCHEMA_UNSUPPORTED"
    ):
        snapshot(text, path)
    assert path.read_bytes() == original


@pytest.mark.synthetic_hdf_layout
def test_hdf_only_infiltration_override_loss_is_rejected(tmp_path):
    text, path, _ = fixture(tmp_path)
    with h5py.File(path, "r+") as hdf:
        hdf.create_dataset("Geometry/Infiltration/Base Overrides", data=[75.0])
    expected = snapshot(text, path)
    with h5py.File(path, "r+") as hdf:
        del hdf["Geometry/Infiltration/Base Overrides"]
    assert (
        "Geometry/Infiltration/Base Overrides"
        in validate(text, path, expected, time.time() - 1)[0]
    )


@pytest.mark.synthetic_hdf_layout
@pytest.mark.parametrize("name", [*CELL_PRODUCTS, *FACE_PRODUCTS])
def test_missing_product_is_rejected_even_with_populated_topology(
    tmp_path, monkeypatch, name
):
    text, path, expected = fixture(tmp_path)
    with h5py.File(path, "r+") as hdf:
        del hdf[f"{AREA}/Synthetic/{name}"]
    changed, missing, _ = validate(text, path, expected, time.time() - 1)
    assert not changed
    assert f"{AREA}/Synthetic/{name}" in missing


def test_stale_parent_products_are_invalidated_without_restoring_them(tmp_path):
    _, path, _ = fixture(tmp_path)
    with h5py.File(path, "r+") as hdf:
        del hdf[f"{AREA}/Synthetic/Cells Minimum Elevation"]
        hdf.create_dataset(
            f"{AREA}/Synthetic/Cells Minimum Elevation", data=np.ones(800)
        )
        hdf.create_dataset(
            "Geometry/Land Cover (Manning's n)/Internal Faces", data=[999]
        )
    removed = invalidate_products(path)
    assert f"{AREA}/Synthetic/Cells Minimum Elevation" in removed
    with h5py.File(path, "r") as hdf:
        assert f"{AREA}/Synthetic/Cells Minimum Elevation" not in hdf
        assert f"{AREA}/Synthetic/Cells Center Coordinate" in hdf
        assert "Projection" in hdf
        assert "Geometry/Land Cover (Manning's n)/Internal Faces" not in hdf


@pytest.mark.synthetic_hdf_layout
@pytest.mark.parametrize("span", [[0, -1], [3, 2], [0, 0]])
def test_malformed_active_cell_table_ranges_fail(tmp_path, monkeypatch, span):
    text, path, expected = fixture(tmp_path)
    with h5py.File(path, "r+") as hdf:
        hdf[f"{AREA}/Synthetic/Cells Volume Elevation Info"][0] = span
    assert any(
        "invalid packed ranges" in error
        for error in validate(text, path, expected, time.time() - 1)[1]
    )


@pytest.mark.synthetic_hdf_layout
def test_authored_projection_value_change_fails(tmp_path, monkeypatch):
    text, path, expected = fixture(tmp_path)
    with h5py.File(path, "r+") as hdf:
        del hdf["Projection"]
        hdf.create_dataset("Projection", data=np.bytes_("different CRS"))
    assert validate(text, path, expected, time.time() - 1)[0] == ["Projection"]


@pytest.mark.synthetic_hdf_layout
def test_projection_accepts_equivalent_native_wkt_encoding(tmp_path):
    from pyproj import CRS

    text, path, _ = fixture(tmp_path)
    source = CRS.from_epsg(2278)
    before = source.to_wkt(version="WKT1_ESRI")
    after = source.to_wkt(version="WKT2_2019")
    with h5py.File(path, "r+") as hdf:
        hdf.attrs["Projection"] = np.bytes_(before)
    expected = snapshot(text, path)
    with h5py.File(path, "r+") as hdf:
        hdf.attrs["Projection"] = after
    assert validate(text, path, expected, time.time() - 1)[0] == []


@pytest.mark.parametrize("different", ["EPSG:2277", "OGC:CRS84"])
def test_real_projection_or_axis_change_is_rejected(different):
    reference = "EPSG:2278" if different == "EPSG:2277" else "EPSG:4326"
    assert not _projection_equal(reference, different)


def test_native_esri_projection_rounding_and_parallel_order_are_equivalent():
    from pyproj import CRS

    after = CRS.from_epsg(2278).to_wkt(version="WKT1_ESRI")
    before = (
        after.replace(
            'PARAMETER["False_Northing",13123333.333]',
            'PARAMETER["False_Northing",13123333.33333333]',
        )
        .replace(
            'PARAMETER["Standard_Parallel_1",30.2833333333333]',
            'PARAMETER["Standard_Parallel_1",28.38333333333333]',
        )
        .replace(
            'PARAMETER["Standard_Parallel_2",28.3833333333333]',
            'PARAMETER["Standard_Parallel_2",30.28333333333333]',
        )
    )
    assert before != after
    assert _projection_equal(before, after)


@pytest.mark.synthetic_hdf_layout
def test_unchanged_text_does_not_hide_missing_authored_bc(tmp_path, monkeypatch):
    text, path, expected = fixture(tmp_path)
    expected["features"]["Geometry/Boundary Condition Lines"] = 1
    expected["feature_geometry"]["Geometry/Boundary Condition Lines"] = [
        {
            "name": "Inlet",
            "storage_area": "Synthetic",
            "coordinates": np.array([[0.0, 0.0], [1.0, 0.0]]),
        }
    ]
    assert (
        "Geometry/Boundary Condition Lines"
        in validate(text, path, expected, time.time() - 1)[0]
    )


def test_empty_authored_2d_area_is_rejected(tmp_path, monkeypatch):
    text, path, expected = fixture(tmp_path)
    expected["areas"]["Synthetic"]["seed_count"] = 0
    assert any(
        "no computation points" in error
        for error in validate(text, path, expected, time.time() - 1)[1]
    )


@pytest.mark.synthetic_hdf_layout
def test_text_modification_is_not_accepted_as_recompiled_input(tmp_path, monkeypatch):
    text, path, expected = fixture(tmp_path)
    text.write_text("Geom Title=changed\n")
    assert "geometry text" in validate(text, path, expected, time.time() - 1)[0]
    assert expected["text_sha256"] != hashlib.sha256(text.read_bytes()).hexdigest()


@pytest.mark.synthetic_hdf_layout
@pytest.mark.parametrize("file_type", ["HEC-RAS Geometry", "HEC-RAS Results"])
@pytest.mark.parametrize("version", ["HEC-RAS 7.0.1 June 2026", "HEC-RAS 7.1"])
def test_7x_product_invalidation_preserves_authored_geometry(tmp_path, version, file_type):
    text, path, expected = fixture(tmp_path)
    with h5py.File(path, "r+") as hdf:
        hdf.attrs["File Version"] = version
        hdf.attrs["File Type"] = file_type
        seeds = hdf[f"{AREA}/Cell Points"][()]
        perimeter = hdf[f"{AREA}/Polygon Points"][()]
        hdf[f"{AREA}/Synthetic"].attrs["Property Tables Last Computed"] = "old"
    removed = invalidate_products(path)
    assert f"{AREA}/Synthetic/Cells Volume Elevation Info" in removed
    with h5py.File(path) as hdf:
        np.testing.assert_array_equal(hdf[f"{AREA}/Cell Points"][()], seeds)
        np.testing.assert_array_equal(hdf[f"{AREA}/Polygon Points"][()], perimeter)
        assert "Property Tables Last Computed" not in hdf[f"{AREA}/Synthetic"].attrs
    assert invalidate_products(path) == []
    assert validate(text, path, expected, time.time() - 1)[1]


def test_invalidation_does_not_make_the_hdf_newer_than_its_text(tmp_path):
    """HEC-RAS 6.6 rebuilds the stored mesh when the geometry HDF is the newer file."""
    text, path, _ = fixture(tmp_path)
    older = text.stat().st_mtime_ns - 60_000_000_000
    os.utime(path, ns=(older, older))
    assert invalidate_products(path)
    assert path.stat().st_mtime_ns == older
    assert invalidate_products(path) == []
    assert path.stat().st_mtime_ns == older


@pytest.mark.parametrize("version", ["HEC-RAS 8.0", "HEC-RAS 70.1", "unknown"])
def test_unsupported_product_version_does_not_modify_file(tmp_path, version):
    _, path, _ = fixture(tmp_path)
    with h5py.File(path, "r+") as hdf:
        hdf.attrs["File Version"] = version
    before = path.read_bytes()
    with pytest.raises(ValueError, match="GEOMETRY_CACHE_SCHEMA_UNSUPPORTED"):
        invalidate_products(path)
    assert path.read_bytes() == before


@pytest.mark.parametrize("group", ["Results", "Event Conditions", "Plan Data"])
def test_7x_results_file_is_not_invalidated(tmp_path, group):
    _, path, _ = fixture(tmp_path)
    with h5py.File(path, "r+") as hdf:
        hdf.attrs["File Version"] = "HEC-RAS 7.0.1 June 2026"
        hdf.attrs["File Type"] = "HEC-RAS Results"
        hdf.create_group(group)
    before = path.read_bytes()
    with pytest.raises(ValueError, match="GEOMETRY_CACHE_SCHEMA_UNSUPPORTED"):
        invalidate_products(path)
    assert path.read_bytes() == before


@pytest.mark.synthetic_hdf_layout
@pytest.mark.parametrize(
    ("section_type", "marker", "needs_family_curves"),
    [
        (2, "Bridge Culvert-", True),
        (3, "Bridge Culvert-", True),
        (4, "Bridge Culvert-", True),
        (4, "", True),
        (5, "IW Pilot Flow=0", False),
        # Native lateral structures are type 6 sections with no marker line.
        (6, "", False),
        # The authored section type decides, whatever marker accompanies it.
        (2, "IW Pilot Flow=0", True),
        (3, "Lat Struct=", True),
        # A bridge or culvert marker still requires curves when its section
        # type is not 2-4.
        (5, "Bridge Culvert-", True),
    ],
)
def test_1d_structure_family_curve_requirement(
    tmp_path, section_type, marker, needs_family_curves
):
    text = tmp_path / "Example.g01"
    text.write_text(f"Type RM Length L Ch R = {section_type},100,0,0,0\n{marker}\n")
    path = text.with_suffix(".g01.hdf")
    expected = snapshot(text, path)
    with h5py.File(path, "w") as hdf:
        hdf.create_dataset("Geometry/GeomPreprocess/Node Info/Node Attributes", data=[0])
        hdf.create_dataset("Geometry/Structures/Attributes", data=[0])
        hdf.create_group("Geometry/Structures/Property Tables")

    changed, missing, evidence = validate(text, path, expected, time.time())
    assert changed == []
    assert missing == (["Geometry/Structures/Property Tables"] if needs_family_curves else [])
    assert evidence["products_complete"] is not needs_family_curves


BREAKLINES = "Geometry/2D Flow Area Break Lines"


def _breakline_case(tmp_path, authored, stored, path=BREAKLINES, prefix="BreakLine"):
    """Authored text features and a native HDF table holding ``stored`` points."""
    from ras_commander.geom._preprocess_contract import _text_features

    arc = "Polyline" if prefix == "BreakLine" else "Arc"
    name_key = f"{prefix} Name=" if prefix == "BreakLine" else "BC Line Name="
    arc_key = f"{prefix} {arc}=" if prefix == "BreakLine" else "BC Line Arc="
    lines = [
        name_key + "Breakline 48",
        f"{arc_key} {len(authored)}",
        "".join(f"{x:16.6f}{y:16.6f}" for x, y in authored),
    ]
    features = _text_features(lines, name_key, arc_key)
    hdf_path = tmp_path / "Synthetic.g01.hdf"
    with h5py.File(hdf_path, "w") as hdf:
        group = hdf.create_group(path)
        group.create_dataset(
            "Attributes", data=np.array([(b"Breakline 48",)], dtype=[("Name", "S16")])
        )
        group.create_dataset("Polyline Info", data=[[0, len(stored), 0, 1]])
        group.create_dataset(
            "Polyline Points", data=np.asarray(stored, dtype=float).reshape(-1, 2)
        )
    return hdf_path, features


@pytest.mark.synthetic_hdf_layout
def test_one_point_breakline_stored_verbatim_is_preserved(tmp_path):
    """HEC-RAS 7.0.1 keeps an authored 1-point breakline as one point.

    BLE San Gabriel areas (HEC-RAS 7.0.1) carry 4-13 such breaklines each; the
    contract's two-point minimum reported every one as changed.
    """
    from ras_commander.geom._preprocess_contract import _feature_issues

    point = [(3106917.835786, 10252179.548139)]
    path, features = _breakline_case(tmp_path, point, point)
    with h5py.File(path, "r") as hdf:
        assert _feature_issues(hdf, BREAKLINES, features) == []


@pytest.mark.synthetic_hdf_layout
@pytest.mark.parametrize(
    "authored, stored",
    [
        ([(10.0, 20.0)], [(10.5, 20.0)]),            # moved point
        ([(10.0, 20.0)], np.empty((0, 2))),          # point dropped
        ([(10.0, 20.0), (30.0, 40.0)], [(10.0, 20.0)]),  # line shortened to a point
    ],
    ids=["moved", "dropped", "shortened"],
)
def test_one_point_breakline_real_changes_still_fail(tmp_path, authored, stored):
    from ras_commander.geom._preprocess_contract import _feature_issues

    path, features = _breakline_case(tmp_path, authored, stored)
    with h5py.File(path, "r") as hdf:
        assert _feature_issues(hdf, BREAKLINES, features) == [
            f"{BREAKLINES}/0: authored identity or coordinates changed"
        ]


@pytest.mark.synthetic_hdf_layout
def test_one_point_boundary_line_is_still_rejected(tmp_path):
    from ras_commander.geom._preprocess_contract import _feature_issues

    point = [(10.0, 20.0)]
    bc = "Geometry/Boundary Condition Lines"
    path, features = _breakline_case(tmp_path, point, point, path=bc, prefix="BC")
    with h5py.File(path, "r") as hdf:
        assert _feature_issues(hdf, bc, features) == [
            f"{bc}/0: authored identity or coordinates changed"
        ]


def _projection_attribute_fixture(tmp_path, wkt):
    text, path, _ = fixture(tmp_path)
    with h5py.File(path, "r+") as hdf:
        hdf.attrs["Projection"] = np.bytes_(wkt)
    expected = snapshot(text, path)
    expected["areas"] = {"Synthetic": {"seed_count": 2}}
    assert "/@Projection" in expected["attributes"]
    return text, path, expected


@pytest.mark.synthetic_hdf_layout
def test_projection_attribute_removed_by_native_preprocessing_is_not_an_input_change(tmp_path):
    """HEC-RAS 7.0.1 removes /@Projection when the project's .prj is unavailable.

    Observed on RasExamples Chippewa_2D g01 (its .rasmap names a projection
    file the example does not ship) and on BLE San Gabriel areas.
    """
    from pyproj import CRS

    text, path, expected = _projection_attribute_fixture(
        tmp_path, CRS.from_epsg(26915).to_wkt(version="WKT1_ESRI")
    )
    with h5py.File(path, "r+") as hdf:
        del hdf.attrs["Projection"]
    changed, missing, evidence = validate(text, path, expected, time.time() - 1)
    assert changed == missing == []
    assert evidence["projection_attributes_cleared"] == ["/@Projection"]


@pytest.mark.synthetic_hdf_layout
def test_projection_attribute_replaced_by_a_different_crs_still_fails(tmp_path):
    from pyproj import CRS

    text, path, expected = _projection_attribute_fixture(
        tmp_path, CRS.from_epsg(26915).to_wkt(version="WKT1_ESRI")
    )
    with h5py.File(path, "r+") as hdf:
        hdf.attrs["Projection"] = np.bytes_(CRS.from_epsg(26916).to_wkt(version="WKT1_ESRI"))
    changed, _, evidence = validate(text, path, expected, time.time() - 1)
    assert changed == ["/@Projection"]
    assert evidence["projection_attributes_cleared"] == []


@pytest.mark.synthetic_hdf_layout
def test_removed_projection_dataset_still_fails(tmp_path):
    text, path, expected = fixture(tmp_path)
    with h5py.File(path, "r+") as hdf:
        del hdf["Projection"]
    assert "Projection" in validate(text, path, expected, time.time() - 1)[0]


@pytest.mark.synthetic_hdf_layout
def test_other_removed_association_attribute_still_fails(tmp_path):
    text, path, _ = fixture(tmp_path)
    with h5py.File(path, "r+") as hdf:
        hdf["Geometry"].attrs["Terrain Filename"] = np.bytes_("Terrain.hdf")
    expected = snapshot(text, path)
    expected["areas"] = {"Synthetic": {"seed_count": 2}}
    with h5py.File(path, "r+") as hdf:
        del hdf["Geometry"].attrs["Terrain Filename"]
    assert validate(text, path, expected, time.time() - 1)[0] == ["Geometry@Terrain Filename"]
