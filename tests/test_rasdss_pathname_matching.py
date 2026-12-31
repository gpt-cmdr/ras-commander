"""HEC-compatible D-part matching for referenced DSS pathnames.

HEC-RAS selects a referenced time series by its A/B/C/E/F parts and the
simulation window. The D part written in an unsteady-flow ``DSS Path=`` is
often blank or a date inside the data, not a stored block start date.

The pure matching tests always run. The file-backed tests write small
synthetic DSS files with the native ``ras-commander-fast-dss`` engine and are
skipped when that optional engine is not installed.
"""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from ras_commander.dss import RasDss


HOURLY = [
    "//SPR/FLOW/01MAY2019/1HOUR/RUN1/",
    "//SPR/FLOW/01JUN2019/1HOUR/RUN1/",
    "//SPR/STAGE/01MAY2019/1HOUR/RUN1/",
    "//SPR/FLOW/01MAY2019/1HOUR/RUN2/",
]


def test_exact_pathname_matches():
    assert RasDss.find_matching_pathnames(HOURLY[0], HOURLY) == [HOURLY[0]]


def test_blank_d_part_matches_every_block_of_the_series():
    assert RasDss.find_matching_pathnames("//SPR/FLOW//1HOUR/RUN1/", HOURLY) == [
        HOURLY[0],
        HOURLY[1],
    ]


def test_reference_date_matches_the_block_that_covers_it():
    assert RasDss.find_matching_pathnames(
        "//SPR/FLOW/15MAY2019/1HOUR/RUN1/", HOURLY
    ) == [HOURLY[0]]
    # Outside every stored block: no match.
    assert RasDss.find_matching_pathnames(
        "//SPR/FLOW/15JUL2019/1HOUR/RUN1/", HOURLY
    ) == []


def test_reference_date_range_matches_each_overlapping_block():
    assert RasDss.find_matching_pathnames(
        "//SPR/FLOW/31MAY2019 - 02JUN2019/1HOUR/RUN1/", HOURLY
    ) == [HOURLY[0], HOURLY[1]]


def test_other_parts_still_have_to_match():
    # Wrong F part, wrong C part, and a malformed reference.
    assert RasDss.find_matching_pathnames("//SPR/FLOW//1HOUR/RUN9/", HOURLY) == []
    assert RasDss.find_matching_pathnames("//SPR/PRECIP//1HOUR/RUN1/", HOURLY) == []
    assert RasDss.find_matching_pathnames("SPR/FLOW//1HOUR/RUN1", HOURLY) == []
    # A blank A part is literal, not a wildcard.
    assert RasDss.find_matching_pathnames(
        "/OTHER/SPR/FLOW//1HOUR/RUN1/", HOURLY
    ) == []


def test_parts_compare_case_insensitively_as_catalogs_store_mixed_case():
    catalog = ["//SPR/FLOW/01May2019/1Hour/RUN1/"]
    assert RasDss.find_matching_pathnames(
        "//SPR/FLOW/20MAY2019/1HOUR/RUN1/", catalog
    ) == catalog


@pytest.mark.parametrize(
    ("interval", "block_start", "inside", "outside"),
    [
        ("5MIN", "01MAY2019", "01MAY2019", "02MAY2019"),       # daily blocks
        ("15MIN", "01MAY2019", "31MAY2019", "01JUN2019"),      # monthly blocks
        ("1DAY", "01JAN2019", "31DEC2019", "01JAN2020"),       # yearly blocks
        ("1MON", "01JAN2010", "31DEC2019", "01JAN2020"),       # decade blocks
        ("1YEAR", "01JAN1900", "31DEC1999", "01JAN2000"),      # century blocks
        ("IR-MONTH", "01MAY2019", "20MAY2019", "01JUN2019"),   # irregular
    ],
)
def test_block_length_follows_the_hec_dss_interval(interval, block_start, inside, outside):
    catalog = [f"//SPR/FLOW/{block_start}/{interval}/RUN1/"]
    assert RasDss.find_matching_pathnames(
        f"//SPR/FLOW/{inside}/{interval}/RUN1/", catalog
    ) == catalog
    assert RasDss.find_matching_pathnames(
        f"//SPR/FLOW/{outside}/{interval}/RUN1/", catalog
    ) == []


def test_unknown_interval_requires_an_exact_d_part():
    catalog = ["//SPR/GRID/01MAY2019:0100/01MAY2019:0200/AORC/"]
    assert RasDss.find_matching_pathnames(
        "//SPR/GRID/01MAY2019:0100/01MAY2019:0200/AORC/", catalog
    ) == catalog
    assert RasDss.find_matching_pathnames(
        "//SPR/GRID/01MAY2019/01MAY2019:0200/AORC/", catalog
    ) == []


def test_strict_d_part_keeps_exact_matching():
    assert RasDss.find_matching_pathnames(
        "//SPR/FLOW//1HOUR/RUN1/", HOURLY, strict_d_part=True
    ) == []
    assert RasDss.find_matching_pathnames(
        HOURLY[0], HOURLY, strict_d_part=True
    ) == [HOURLY[0]]


# ---------------------------------------------------------------------------
# Real synthetic DSS files (native engine)
# ---------------------------------------------------------------------------


@pytest.fixture
def hourly_dss(tmp_path, monkeypatch):
    pytest.importorskip("ras_commander_fast_dss")
    # The CI shadow job sets RAS_COMMANDER_DSS_BACKEND, which overrides
    # RasDss.backend and would start the JVM for these native-only writes.
    monkeypatch.delenv("RAS_COMMANDER_DSS_BACKEND", raising=False)
    monkeypatch.setattr(RasDss, "backend", "native")
    dss_file = tmp_path / "synthetic.dss"
    times = pd.date_range("2019-05-30", periods=72, freq="h")
    RasDss.write_timeseries(
        dss_file,
        "//SPR/FLOW//1HOUR/RUN1/",
        times,
        np.arange(72, dtype=float),
        dss_version=7,
    )
    return dss_file


def test_check_pathname_accepts_hec_ras_style_references(hourly_dss):
    stored = RasDss.get_catalog(hourly_dss)["pathname"].astype(str).tolist()
    # The 72 hourly values span the May and June 2019 blocks.
    assert len(stored) == 2

    for reference in (
        "//SPR/FLOW//1HOUR/RUN1/",           # blank D part
        "//SPR/FLOW/31MAY2019/1HOUR/RUN1/",  # date inside a block
        "//SPR/FLOW/01JUN2019/1HOUR/RUN1/",  # block start date
    ):
        assert RasDss.check_pathname(hourly_dss, reference).is_valid, reference
        assert RasDss.is_pathname_available(hourly_dss, reference), reference

    result = RasDss.check_pathname_exists(hourly_dss, "//SPR/FLOW//1HOUR/RUN1/")
    assert result.passed is True
    assert result.details["matched_count"] == 2
    assert sorted(result.details["matched_pathnames"]) == sorted(stored)


def test_check_pathname_still_rejects_absent_series(hourly_dss):
    for reference in (
        "//SPR/FLOW//1HOUR/RUN2/",           # different F part
        "//SPR/PRECIP-EXCESS//5MIN/RUN1/",   # different record
        "//SPR/FLOW/15JUL2019/1HOUR/RUN1/",  # no block covers the date
    ):
        assert not RasDss.check_pathname(hourly_dss, reference).is_valid, reference
        assert not RasDss.check_pathname_exists(hourly_dss, reference).passed


def test_strict_d_part_option_restores_exact_matching(hourly_dss):
    assert not RasDss.check_pathname(
        hourly_dss, "//SPR/FLOW//1HOUR/RUN1/", strict_d_part=True
    ).is_valid
    assert not RasDss.is_pathname_available(
        hourly_dss, "//SPR/FLOW/31MAY2019/1HOUR/RUN1/", strict_d_part=True
    )
    stored = RasDss.get_catalog(hourly_dss)["pathname"].astype(str).tolist()
    assert RasDss.check_pathname(hourly_dss, stored[0], strict_d_part=True).is_valid


def test_case_stored_by_hec_dss_is_not_a_warning(tmp_path):
    pytest.importorskip("ras_commander_fast_dss")
    pathname = "/BASIN/SUBBASIN-1/FLOW/01JAN2020/1HOUR/RUN 1/"
    dss_file = tmp_path / "flow.dss"
    index = pd.date_range("2020-01-01", "2020-01-02", freq="h")
    RasDss.write_timeseries(dss_file, pathname, index, list(range(len(index))), units="CFS")
    # HEC-DSS stores 01Jan2020 and 1Hour, whatever case was written
    assert pathname not in RasDss.get_catalog(dss_file)["pathname"].tolist()

    result = RasDss.check_pathname_exists(dss_file, pathname)

    assert result.passed
    assert result.severity.name == "INFO"
