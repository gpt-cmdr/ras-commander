"""Regression tests for GeomLandCover.remove_mannings_region on a real example geometry."""

import re
import shutil
from pathlib import Path

import pytest

from ras_commander.RasExamples import RasExamples
from ras_commander.geom.GeomLandCover import GeomLandCover

gpd = pytest.importorskip("geopandas")
Polygon = pytest.importorskip("shapely.geometry").Polygon

NATIVE_REGION = "Flat Area"
ADDED_REGION = "Added Area"
TIME_PREFIX = b"LCMann Region Time="


@pytest.fixture(scope="module")
def muncie_project(tmp_path_factory):
    output_path = tmp_path_factory.mktemp("ras_examples")
    try:
        return RasExamples.extract_project(
            "Muncie",
            output_path=output_path,
            suffix="remove_mannings_region",
        )
    except Exception as exc:
        pytest.skip(f"Muncie example project unavailable: {exc}")


@pytest.fixture
def muncie_g04(muncie_project, tmp_path):
    source = Path(muncie_project) / "Muncie.g04"
    if not source.exists():
        pytest.skip("Muncie.g04 was not extracted")
    target = tmp_path / "Muncie.g04"
    shutil.copy2(source, target)
    return target


def _add_second_region(geom_file: Path) -> None:
    polygon = Polygon(
        [(406800.0, 1802800.0), (406900.0, 1802810.0), (406880.0, 1802900.0)]
    )
    regions = gpd.GeoDataFrame({"Name": [ADDED_REGION], "geometry": [polygon]})
    GeomLandCover.set_mannings_region_polygons(geom_file, regions, create_backup=False)


def _region_names(geom_file: Path) -> set:
    return set(GeomLandCover.get_region_mannings_n(geom_file)["Region Name"])


def _without_block(data: bytes, start_marker: bytes, end_marker: bytes) -> bytes:
    """Cut the bytes from start_marker up to (not including) end_marker."""
    start = data.index(start_marker)
    end = data.index(end_marker, start)
    return data[:start] + data[end:]


def _mask_region_time(data: bytes) -> bytes:
    return re.sub(rb"LCMann Region Time=[^\r\n]*", TIME_PREFIX + b"<time>", data)


def test_remove_first_of_two_regions_leaves_rest_byte_identical(muncie_g04):
    _add_second_region(muncie_g04)
    assert _region_names(muncie_g04) == {NATIVE_REGION, ADDED_REGION}
    before = muncie_g04.read_bytes()

    assert GeomLandCover.remove_mannings_region(muncie_g04, NATIVE_REGION) is True

    after = muncie_g04.read_bytes()
    assert _region_names(muncie_g04) == {ADDED_REGION}
    assert b"LCMann Region Name=Flat Area" not in after
    assert b"medium density residential,0.072" not in after
    assert b"LCMann Region Polygon=41" not in after

    expected = _without_block(
        before,
        b"LCMann Region Name=Flat Area",
        b"LCMann Region Name=" + ADDED_REGION.encode(),
    )
    assert _mask_region_time(after) == _mask_region_time(expected)

    # Base table and the surviving region keep their exact bytes.
    base_table = before[before.index(b"LCMann Table=6"):before.index(b"LCMann Region Name=")]
    assert b"medium density residential,0.08" in base_table
    assert base_table in after
    added_block = before[before.index(b"LCMann Region Name=" + ADDED_REGION.encode()):]
    added_block = added_block[:added_block.index(b"Chan Stop Cuts=")]
    assert added_block in after
    assert len(GeomLandCover.get_base_mannings_n(muncie_g04)) == 6

    # The Region Time stamp changed to "now", as the other region setters do.
    new_time = re.search(rb"LCMann Region Time=([^\r\n]*)", after).group(1)
    assert re.fullmatch(rb"[A-Z][a-z]{2}/\d{2}/\d{4} \d{2}:\d{2}:\d{2}", new_time)
    assert after.count(TIME_PREFIX) == 1

    backup = muncie_g04.with_suffix(".g04.bak")
    assert backup.read_bytes() == before


def test_remove_last_region_preserves_crlf_and_following_records(muncie_g04):
    lf_text = muncie_g04.read_bytes().replace(b"\r\n", b"\n")
    crlf = lf_text.replace(b"\n", b"\r\n")
    muncie_g04.write_bytes(crlf)
    assert _region_names(muncie_g04) == {NATIVE_REGION}

    assert GeomLandCover.remove_mannings_region(
        muncie_g04, f"  {NATIVE_REGION} ", create_backup=False
    )

    after = muncie_g04.read_bytes()
    assert GeomLandCover.get_region_mannings_n(muncie_g04).empty
    # The Region Time record stays and is restamped from its 1899 sentinel.
    assert TIME_PREFIX in after
    assert b"LCMann Region Time=Dec/30/1899 00:00:00" in crlf
    assert b"LCMann Region Time=Dec/30/1899 00:00:00" not in after
    assert b"\n" not in after.replace(b"\r\n", b"")
    expected = _without_block(crlf, b"LCMann Region Name=Flat Area", b"Chan Stop Cuts=")
    assert _mask_region_time(after) == _mask_region_time(expected)
    assert not muncie_g04.with_suffix(".g04.bak").exists()


def test_remove_region_keeps_non_utf8_bytes_and_blank_separators(muncie_g04):
    data = muncie_g04.read_bytes()
    # A cp1252 byte (0xE9, invalid UTF-8) in an unrelated record, and blank
    # separator lines between the region polygon and the next record.
    data = data.replace(b"Geom Title=", b"Geom Title=Caf\xe9 ", 1)
    data = data.replace(b"\nChan Stop Cuts=", b"\n\n\nChan Stop Cuts=", 1)
    muncie_g04.write_bytes(data)

    assert GeomLandCover.remove_mannings_region(muncie_g04, NATIVE_REGION, create_backup=False)

    after = muncie_g04.read_bytes()
    assert b"Geom Title=Caf\xe9 " in after
    assert b"\n\n\nChan Stop Cuts=" in after
    expected = _without_block(data, b"LCMann Region Name=Flat Area", b"\n\nChan Stop Cuts=")
    assert _mask_region_time(after) == _mask_region_time(expected)


def test_remove_missing_region_raises_and_leaves_file_untouched(muncie_g04):
    before = muncie_g04.read_bytes()

    with pytest.raises(ValueError, match="not found"):
        GeomLandCover.remove_mannings_region(muncie_g04, "No Such Region")
    with pytest.raises(ValueError, match="not found"):
        GeomLandCover.remove_mannings_region(muncie_g04, "flat area")  # case-sensitive
    with pytest.raises(ValueError, match="empty"):
        GeomLandCover.remove_mannings_region(muncie_g04, "   ")

    assert muncie_g04.read_bytes() == before
    assert not muncie_g04.with_suffix(".g04.bak").exists()


def test_remove_missing_file_raises(tmp_path):
    with pytest.raises(FileNotFoundError):
        GeomLandCover.remove_mannings_region(tmp_path / "absent.g01", NATIVE_REGION)
