"""Tests for RasDssPlanExport: derive, export and compare plan-HDF DSS records.

Two tiers:

* always-on tier: a small plan HDF with the HEC-RAS 7.0 ``Output Blocks`` layout is
  written with h5py and exported into DSS6/DSS7 files made by ras-commander-fast-dss.
  It pins the export contract (opt-in, run-copy only, replace a stored series or refuse,
  never prune, other-F non-interference, lock refusal) and the FAST-DSS facts the design relies on.
* oracle tier: retained HEC-RAS 7.0 native outputs of stock example projects
  (3ReachUnsteady, JunctionHydraulics, Muncie, BaldEagleDamBrk, Canal). Set
  ``RAS_COMMANDER_DSS_ORACLE_ROOT`` to the folder that holds them; the tier is skipped
  otherwise. It compares exported records with the native records bit for bit.
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

h5py = pytest.importorskip("h5py")
fd = pytest.importorskip("ras_commander_fast_dss")

from ras_commander.dss._backend import native_feature
from ras_commander.dss.RasDssPlanExport import RasDssPlanExport as X
from ras_commander.dss.RasDssPlanExport import REPLACE_FEATURE, _parse_stamp

pytestmark = pytest.mark.skipif(
    not native_feature("write_batch"), reason="ras-commander-fast-dss with write_batch not installed"
)

F_PART = "TEST"
STAMPS = [f"01SEP1998 {h:02d}:00:00" for h in range(1, 24)] + ["02SEP1998 00:00:00", "02SEP1998 01:00:00"]


def _plan_hdf(path: Path, *, shift: float = 0.0, f_part: str = F_PART, nrows: int = 25) -> Path:
    n = nrows
    attrs = np.array(
        [(b"Green", b"Upper", b"100", b"xs1"), (b"Green", b"Upper", b"90.5", b"xs2")],
        dtype=[("River", "S16"), ("Reach", "S16"), ("Station", "S8"), ("Name", "S16")],
    )
    flow = (np.arange(n * 2, dtype=np.float32).reshape(n, 2) * 3.0 + shift).astype(np.float32)
    stage = (np.arange(n * 2, dtype=np.float32).reshape(n, 2) * 0.01 + 500.0 + shift).astype(np.float32)
    with h5py.File(path, "w") as f:
        f.create_group("Plan Data/Plan Information").attrs["Plan ShortID"] = np.bytes_(f_part)
        ts = f.create_group(
            "Results/Unsteady/Output/Output Blocks/DSS Hydrograph Output/Unsteady Time Series"
        )
        ts.create_dataset("Time Date Stamp", data=np.array([s.encode() for s in STAMPS[:n]], dtype="S19"))
        xs = ts.create_group("Cross Sections")
        xs.create_dataset("Cross Section Attributes", data=attrs)
        ds = xs.create_dataset("Flow", data=flow)
        ds.attrs["Variable Units"] = "cfs"
        ds = xs.create_dataset("Water Surface", data=stage)
        ds.attrs["Variable Units"] = "Feet"
    return path


def _dss(path: Path, version: int) -> Path:
    fd.create(path, version=version)
    return path


def _read(path: Path, pathname: str):
    with fd.open(str(path)) as f:
        return f.read_record_arrays(pathname)


def _sig(path: Path, pathname: str):
    """Content signature of one record: series values+times, or paired-data x/y."""
    with fd.open(str(path)) as f:
        try:
            r = f.read_record_arrays(pathname)
            return ("ts", r["times"].tobytes(), r["values"].tobytes())
        except Exception as exc:
            if "not a supported" not in str(exc):
                raise
            pdv = f.read_paired_data(pathname)
            return ("pd", pdv.ordinates.tobytes(), pdv.values.tobytes(), pdv.units_dependent, pdv.type_dependent)


def _blocks(path: Path):
    with fd.open(str(path)) as f:
        return sorted(f.catalog()["pathname"])


# ----------------------------------------------------------------------------- derive


def test_derive_records_names_units_and_f_part(tmp_path):
    hdf = _plan_hdf(tmp_path / "p.hdf")
    recs = X.derive_records(hdf)
    names = sorted(r["pathname"] for r in recs)
    assert names == sorted(
        f"/Green Upper/{st}/{c}//1HOUR/{F_PART}/" for st in ("100", "90.5") for c in ("FLOW", "STAGE")
    )
    by = {r["pathname"]: r["write"] for r in recs}
    assert by[f"/Green Upper/100/STAGE//1HOUR/{F_PART}/"]["units"] == "ft"
    assert by[f"/Green Upper/100/FLOW//1HOUR/{F_PART}/"]["units"] == "cfs"
    assert all(w["data_type"] == "INST-VAL" and w["values"].dtype == np.float32 for w in by.values())
    assert X.get_plan_f_part(hdf) == F_PART


def test_derive_refuses_unknown_units_and_irregular_axis(tmp_path):
    hdf = _plan_hdf(tmp_path / "p.hdf")
    with h5py.File(hdf, "a") as f:
        f["Results/Unsteady/Output/Output Blocks/DSS Hydrograph Output/Unsteady Time Series/Cross Sections/Flow"].attrs["Variable Units"] = "m3/s"
    with pytest.raises(ValueError, match="no verified DSS units"):
        X.derive_records(hdf)
    hdf2 = _plan_hdf(tmp_path / "q.hdf")
    with h5py.File(hdf2, "a") as f:
        ts = f["Results/Unsteady/Output/Output Blocks/DSS Hydrograph Output/Unsteady Time Series"]
        stamps = ts["Time Date Stamp"][:]
        stamps[5] = b"01SEP1998 05:30:00"
        ts["Time Date Stamp"][...] = stamps
    with pytest.raises(ValueError, match="not regular"):
        X.derive_records(hdf2)


@pytest.mark.parametrize("clock", ["24:00:00", "2400"])
@pytest.mark.parametrize(
    ("day", "expected"),
    [
        ("01SEP1998", "1998-09-02T00:00:00"),
        ("30SEP1998", "1998-10-01T00:00:00"),
        ("28FEB2000", "2000-02-29T00:00:00"),
        ("31DEC1999", "2000-01-01T00:00:00"),
    ],
)
def test_parse_stamp_end_of_day_rolls_to_next_day(day, expected, clock):
    stamp = _parse_stamp(f"{day} {clock}".encode())
    assert stamp == np.datetime64(expected, "s")
    assert stamp.dtype == np.dtype("datetime64[s]")


def test_derive_records_end_of_day_stamps_keep_axis_regular(tmp_path):
    hdf = _plan_hdf(tmp_path / "p.hdf", nrows=4)
    stamps = [b"31DEC1999 23:00:00", b"31DEC1999 24:00:00", b"01JAN2000 01:00:00", b"01JAN2000 02:00:00"]
    with h5py.File(hdf, "a") as f:
        ts = f["Results/Unsteady/Output/Output Blocks/DSS Hydrograph Output/Unsteady Time Series"]
        ts["Time Date Stamp"][...] = np.array(stamps, dtype="S19")
    expected = np.datetime64("1999-12-31T23:00:00", "s") + np.arange(4).astype("timedelta64[h]")
    records = X.derive_records(hdf)
    assert len(records) == 4 and all("//1HOUR/" in r["pathname"] for r in records)
    assert all(np.array_equal(r["write"]["times"], expected) for r in records)


def test_unknown_family_refused(tmp_path):
    with pytest.raises(ValueError, match="unknown record families"):
        X.derive_records(_plan_hdf(tmp_path / "p.hdf"), families=["profile"])


# ----------------------------------------------------------------------------- export


def test_export_round_trip_dss6_bit_equal(tmp_path):
    hdf = _plan_hdf(tmp_path / "p.hdf")
    dss = _dss(tmp_path / "p.dss", 6)
    report = X.export(hdf, dss)
    assert set(report["status"]) == {"written"} and len(report) == 4
    table = X.compare_native(hdf, dss)
    assert set(table["status"]) == {"match"}, table.to_string()


def test_compare_native_max_abs_diff_contract(tmp_path):
    """0.0 without unequal values, the finite maximum otherwise, NaN with no finite unequal pair."""
    hdf = _plan_hdf(tmp_path / "p.hdf")
    dss = _dss(tmp_path / "p.dss", 6)
    X.export(hdf, dss)
    changed = []
    for record in X.derive_records(hdf):
        if record["variable"] != "FLOW":
            continue
        values = record["write"]["values"].copy()
        values[3] = np.nan  # raw=True stores the NaN bits instead of the HEC missing marker
        if "/90.5/" in record["pathname"]:
            values[4] += 2.0
        changed.append({**record["write"], "values": values, "raw": True})
    fd.write_batch(dss, changed, version=6)
    table = X.compare_native(hdf, dss)

    def rows(station, c_part):
        return table[table["pathname"].str.contains(f"/{station}/{c_part}/", regex=False)]

    assert (rows("100", "STAGE")["max_abs_diff"] == 0.0).all()
    nonfinite = rows("100", "FLOW")
    assert nonfinite["n_diff"].tolist() == [1] and nonfinite["max_abs_diff"].isna().all()
    mixed = rows("90.5", "FLOW")
    assert mixed["n_diff"].tolist() == [2] and mixed["max_abs_diff"].tolist() == [2.0]


def test_export_never_creates_a_file(tmp_path):
    with pytest.raises(FileNotFoundError):
        X.export(_plan_hdf(tmp_path / "p.hdf"), tmp_path / "absent.dss")
    assert not (tmp_path / "absent.dss").exists()


def test_dss7_refused_unless_acknowledged(tmp_path):
    hdf = _plan_hdf(tmp_path / "p.hdf")
    dss = _dss(tmp_path / "p7.dss", 7)
    before = dss.read_bytes()
    with pytest.raises(ValueError, match="allow_unverified"):
        X.export(hdf, dss)
    assert dss.read_bytes() == before
    X.export(hdf, dss, allow_unverified=True)
    assert set(X.compare_native(hdf, dss)["status"]) == {"match"}


def test_other_f_parts_untouched_and_stale_same_f_kept(tmp_path):
    hdf = _plan_hdf(tmp_path / "p.hdf")
    dss = _dss(tmp_path / "p.dss", 6)
    other = {
        "kind": "timeseries", "pathname": "/Green Upper/100/STAGE//1HOUR/OTHERPLAN/",
        "values": np.full(25, 7.0, np.float32),
        "times": np.array([np.datetime64("1998-09-01T00:00:00") + np.timedelta64(h, "h") for h in range(1, 26)]),
        "units": "ft", "data_type": "INST-VAL",
    }
    stale = {**other, "pathname": f"/Green Upper/77/STAGE//1HOUR/{F_PART}/"}
    fd.write_batch(dss, [other, stale], version=6)
    other_before = _read(dss, next(p for p in _blocks(dss) if "OTHERPLAN" in p.upper()))
    sig_before = {p: _read(dss, p)["values"].tobytes() for p in _blocks(dss)}
    X.export(hdf, dss)
    after = {p: _read(dss, p)["values"].tobytes() for p in _blocks(dss)}
    # non-interference: every record that existed before is unchanged
    for p, v in sig_before.items():
        assert after[p] == v, p
    # not pruned: the stale same-F record is still there
    assert any("/77/" in p for p in after)
    # the export added only blocks of the four derived records, all with the plan F part
    added = set(after) - set(sig_before)
    assert len(added) >= 4 and all(p.split("/")[6] == F_PART for p in added)
    assert other_before["units"] == "ft"


@pytest.fixture
def replace_engine(monkeypatch):
    """An engine with ``write_batch(mode="replace")``: the installed one when it has the feature.

    No release has it yet. Until then this emulates its documented result with the
    installed engine: every block a series touches is written whole, with missing
    values outside the new series, and no other block changes. It checks the
    exporter's use of the mode, not the engine's implementation.
    """
    if native_feature(REPLACE_FEATURE):
        return "installed"
    merge = fd.write_batch

    def write_batch(dss_file, records, *, version=7, mode=None, **kwargs):
        records = list(records)
        if mode == "replace" and len(_blocks(dss_file)):
            scratch = Path(dss_file).with_suffix(".emulated")
            fd.create(scratch, version=version)
            merge(scratch, records, version=version)
            epoch = np.datetime64("1899-12-31T00:00:00", "s")  # HEC seconds count from here
            whole = []
            for record in records:
                key = record["pathname"].upper().split("/")
                parts = [_read(scratch, p) for p in _blocks(scratch)
                         if p.upper().split("/")[1:4] + p.upper().split("/")[5:] == key[1:4] + key[5:]]
                times = np.sort(np.concatenate([p["times"] for p in parts]))
                stamps = epoch + times.astype("timedelta64[s]")
                values = np.full(len(stamps), np.nan, np.float32)
                at = np.searchsorted(stamps, record["times"])
                assert np.array_equal(stamps[at], record["times"])
                values[at] = record["values"]
                whole.append({**record, "times": stamps, "values": values})
            scratch.unlink()
            records = whole
        return merge(dss_file, records, version=version, **kwargs)

    monkeypatch.setattr(fd, "write_batch", write_batch)
    monkeypatch.setattr(fd, "FEATURES", frozenset(fd.FEATURES) | {REPLACE_FEATURE})
    return "emulated"


@pytest.fixture
def merge_only_engine(monkeypatch):
    monkeypatch.setattr(fd, "FEATURES", frozenset(fd.FEATURES) - {REPLACE_FEATURE})


def _assert_same_content(actual: Path, expected: Path):
    """Same blocks, times and values: nothing of an earlier run is left."""
    assert [p.upper() for p in _blocks(actual)] == [p.upper() for p in _blocks(expected)]
    for p in _blocks(expected):
        a, b = _read(actual, p), _read(expected, p)
        np.testing.assert_array_equal(a["times"], b["times"], err_msg=p)
        np.testing.assert_array_equal(a["values"], b["values"], err_msg=p)


@pytest.mark.parametrize("version", [6, 7])
@pytest.mark.parametrize(("first", "second"), [(25, 13), (13, 25), (25, 25)], ids=["shorter", "longer", "same"])
def test_reexport_equals_a_first_export(tmp_path, replace_engine, version, first, second):
    old = _plan_hdf(tmp_path / "old.hdf", shift=0.0, nrows=first)
    new = _plan_hdf(tmp_path / "new.hdf", shift=10.0, nrows=second)
    dss, fresh = _dss(tmp_path / "p.dss", version), _dss(tmp_path / "fresh.dss", version)
    X.export(old, dss, allow_unverified=True)
    report = X.export(new, dss, allow_unverified=True)
    X.export(new, fresh, allow_unverified=True)
    assert report["status"].tolist() == ["written"] * 4
    _assert_same_content(dss, fresh)


@pytest.mark.parametrize("version", [6, 7])
@pytest.mark.parametrize("rows", [13, 25])
def test_reexport_is_refused_without_replace_mode(tmp_path, merge_only_engine, version, rows):
    dss = _dss(tmp_path / "p.dss", version)
    X.export(_plan_hdf(tmp_path / "old.hdf"), dss, allow_unverified=True)  # a new series is safe to write
    assert len(_blocks(dss)) == 4
    before = dss.read_bytes()
    with pytest.raises(NotImplementedError, match="write_ts_replace_mode.*Nothing was written"):
        X.export(_plan_hdf(tmp_path / "new.hdf", shift=10.0, nrows=rows), dss, allow_unverified=True)
    assert dss.read_bytes() == before


def test_merge_would_leave_the_earlier_tail(tmp_path):
    """The engine behaviour the refusal exists for."""
    dss = _dss(tmp_path / "p.dss", 6)
    X.export(_plan_hdf(tmp_path / "long.hdf", nrows=25), dss)
    short = X.derive_records(_plan_hdf(tmp_path / "short.hdf", shift=10.0, nrows=13))
    fd.write_batch(dss, [r["write"] for r in short], version=6)
    values = _read(dss, next(p for p in _blocks(dss) if "/100/FLOW/" in p))["values"]
    assert values[0] == _read_expected_flow(tmp_path / "short.hdf")[0]
    assert _read_expected_flow(tmp_path / "long.hdf")[20] in values


def _restamp(hdf: Path, start: str) -> Path:
    """Move the hourly time axis of a plan HDF to ``start``."""
    with h5py.File(hdf, "a") as f:
        stamps = f["Results/Unsteady/Output/Output Blocks/DSS Hydrograph Output/Unsteady Time Series/Time Date Stamp"]
        times = pd.date_range(start, periods=len(stamps), freq="h")
        stamps[...] = np.array([t.strftime("%d%b%Y %H:%M:%S").upper().encode() for t in times], dtype="S19")
    return hdf


def test_blocks_beyond_a_shorter_run_are_refused_or_reported(tmp_path, replace_engine):
    """Replace mode rewrites touched blocks only; a run that ends a month earlier leaves the next one."""
    start = "1998-09-30 12:00"
    dss = _dss(tmp_path / "p.dss", 6)
    X.export(_restamp(_plan_hdf(tmp_path / "long.hdf", nrows=25), start), dss)
    october = [p for p in _blocks(dss) if "/01OCT1998/" in p.upper()]
    assert len(october) == 4
    short = _restamp(_plan_hdf(tmp_path / "short.hdf", shift=10.0, nrows=6), start)
    before = dss.read_bytes()
    with pytest.raises(ValueError, match="4 block.*01OCT1998.*keep_other_blocks"):
        X.export(short, dss)
    assert dss.read_bytes() == before

    tails = {p: _read(dss, p)["values"].tobytes() for p in october}
    report = X.export(short, dss, keep_other_blocks=True)
    assert report["status"].tolist() == ["written"] * 4 + ["kept"] * 4
    assert sorted(report.loc[report["status"] == "kept", "pathname"]) == october
    assert {p: _read(dss, p)["values"].tobytes() for p in october} == tails


def test_export_asks_the_engine_to_replace_when_it_can(tmp_path, replace_engine, monkeypatch):
    modes, write = [], fd.write_batch
    monkeypatch.setattr(fd, "write_batch", lambda *a, **k: modes.append(k.get("mode")) or write(*a, **k))
    X.export(_plan_hdf(tmp_path / "p.hdf"), _dss(tmp_path / "p.dss", 6))
    assert modes == ["replace"]


def _read_expected_flow(hdf: Path) -> np.ndarray:
    return next(r for r in X.derive_records(hdf) if r["pathname"].startswith("/Green Upper/100/FLOW"))["write"]["values"]


def test_locked_file_refused(tmp_path, monkeypatch):
    hdf = _plan_hdf(tmp_path / "p.hdf")
    dss = _dss(tmp_path / "p.dss", 6)
    monkeypatch.setattr(fd, "lock_status", lambda p: {"locked": True, "reasons": ("read_array",)})
    from ras_commander_fast_dss.exceptions import DssLockedError

    before = dss.read_bytes()
    with pytest.raises(DssLockedError):
        X.export(hdf, dss)
    assert dss.read_bytes() == before


def test_content_deterministic_across_exports(tmp_path):
    hdf = _plan_hdf(tmp_path / "p.hdf")
    a, b = _dss(tmp_path / "a.dss", 6), _dss(tmp_path / "b.dss", 6)
    X.export(hdf, a)
    X.export(hdf, b)
    assert _blocks(a) == _blocks(b)
    for p in _blocks(a):
        ra, rb = _read(a, p), _read(b, p)
        assert np.array_equal(ra["values"], rb["values"]) and np.array_equal(ra["times"], rb["times"])
        assert (ra["units"], ra["data_type"]) == (rb["units"], rb["data_type"])


# --------------------------------------------------------- FAST-DSS design items (DESIGN section 7)


def test_fastdss_item1_write_clock(tmp_path):
    """DESIGN 7.1: the write-stamp hook is advertised when present, and makes two exports byte-identical."""
    assert native_feature("write_clock") == hasattr(fd, "write_clock")
    if not native_feature("write_clock"):
        pytest.skip("ras-commander-fast-dss without write_clock")
    hdf = _plan_hdf(tmp_path / "p.hdf")
    with fd.write_clock(np.datetime64("2020-01-01T00:00:00").item()):
        files = [_dss(tmp_path / name, 6) for name in ("a.dss", "b.dss")]
        for dss in files:
            X.export(hdf, dss)
    assert files[0].read_bytes() == files[1].read_bytes()


def test_fastdss_item2_unit_truncation_dss6(tmp_path):
    dss = _dss(tmp_path / "u.dss", 6)
    rec = {
        "kind": "timeseries", "pathname": "/A/B/C//1HOUR/F/", "values": np.arange(4, dtype=np.float32),
        "times": np.array([np.datetime64("1998-09-01T01:00:00") + np.timedelta64(h, "h") for h in range(4)]),
        "data_type": "INST-VAL",
    }
    # FAST-DSS refuses (does not truncate) a unit string longer than DSS6's 8 characters,
    # so a caller must shorten units itself; the exporter's unit table never exceeds 8.
    with pytest.raises(ValueError, match="at most 8"):
        fd.write_batch(dss, [{**rec, "units": "feet/feet"}], version=6)
    fd.write_batch(dss, [{**rec, "units": "feet/fee"}], version=6)
    assert _read(dss, next(p for p in _blocks(dss) if "/C/" in p))["units"] == "feet/fee"


def test_fastdss_item3_catalog_last_write_by_version(tmp_path):
    """The catalog gives a last-write time for DSS7 records and none for DSS6 records."""
    hdf = _plan_hdf(tmp_path / "p.hdf")
    last_write = {}
    for version in (6, 7):
        dss = _dss(tmp_path / f"w{version}.dss", version)
        X.export(hdf, dss, allow_unverified=True)
        with fd.open(str(dss)) as f:
            last_write[version] = f.catalog()["last_write"]
        assert len(last_write[version]) == 4
    assert last_write[6].isna().all()
    assert last_write[7].notna().all()


@pytest.mark.parametrize("version", [6, 7])
def test_fastdss_item4_float64_rtd_write(tmp_path, version):
    dss = _dss(tmp_path / "d.dss", version)
    rec = {
        "kind": "timeseries", "pathname": "/A/B/FLOW-CUM//1HOUR/F/",
        "values": np.linspace(0, 5, 4).astype(np.float64),
        "times": np.array([np.datetime64("1998-09-01T01:00:00") + np.timedelta64(h, "h") for h in range(4)]),
        "units": "acre-ft", "data_type": "INST-CUM",
    }
    fd.write_batch(dss, [rec], version=version)
    r = _read(dss, "/A/B/FLOW-CUM/01SEP1998/1HOUR/F/")
    assert r["values"].dtype == np.float64 and r["record_type"] == 105


# --------------------------------------------------------------------------- oracle tier

ORACLE_ROOT = os.environ.get("RAS_COMMANDER_DSS_ORACLE_ROOT")
needs_oracle = pytest.mark.skipif(not ORACLE_ROOT, reason="RAS_COMMANDER_DSS_ORACLE_ROOT not set")

# (id, native dss, native plan hdf, pre-run source dss), relative to the oracle root
ORACLE_CASES = [
    ("3R_p02", "baselines/3R_p02/c1a/3ReachUnsteady.dss", "baselines/3R_p02/c1a/3ReachUnsteady.p02.hdf",
     "baselines/_source/Multiple_Reaches_with_Hydraulic_Structures/3ReachUnsteady.dss"),
    ("JH_p04", "baselines/JH_p04/c1a/JunctionHydraulics.dss", "baselines/JH_p04/c1a/JunctionHydraulics.p04.hdf",
     "baselines/_source/JunctionHydraulics/JunctionHydraulics.dss"),
    ("MU_p04", "baselines/MU_p04/c1a/Muncie.dss", "baselines/MU_p04/c1a/Muncie.p04.hdf",
     "baselines/_source/Muncie/Muncie.dss"),
    ("Canal", "corpus-sciencebase/nav-trace/Canal/canal-control2/run/Canal.dss",
     "corpus-sciencebase/nav-trace/Canal/canal-control2/run/Canal.p01.hdf",
     "corpus-sciencebase/nav-trace-src/Canal/Canal.dss"),
]


def _oracle(rel: str) -> Path:
    p = Path(ORACLE_ROOT) / rel
    if not p.exists():
        pytest.skip(f"retained native not present: {p}")
    return p


@needs_oracle
@pytest.mark.parametrize("case", ORACLE_CASES, ids=[c[0] for c in ORACLE_CASES])
def test_oracle_derived_records_bit_equal_native(case):
    _, dss, hdf, src = case
    table = X.compare_native(_oracle(hdf), _oracle(dss), pre_run_dss=_oracle(src))
    hyd = table[table["family"] == "xs_hydrograph"]
    assert (hyd["status"] == "match").sum() > 0, table.to_string()
    bad = hyd[~hyd["status"].isin(["match", "stale_preexisting", "not_derived"])]
    assert bad.empty, bad.to_string()
    # a derived block must never be missing from, or differ from, native
    assert not table["status"].isin(["mismatch", "missing_native", "missing_derived"]).any(), table.to_string()


@needs_oracle
@pytest.mark.skipif(not native_feature(REPLACE_FEATURE), reason="pre-run copies may hold the series; needs replace mode")
@pytest.mark.parametrize("case", ORACLE_CASES, ids=[c[0] for c in ORACLE_CASES])
def test_oracle_export_into_pre_run_copy_matches_native_and_is_non_interfering(case, tmp_path):
    _, dss, hdf, src = case
    native, source = _oracle(dss), _oracle(src)
    run_copy = tmp_path / source.name
    shutil.copyfile(source, run_copy)
    before = {p: _sig(run_copy, p) for p in _blocks(run_copy)}
    f_part = X.get_plan_f_part(_oracle(hdf))
    X.export(_oracle(hdf), run_copy, keep_other_blocks=True)
    after = _blocks(run_copy)
    written = [p for p in after if p not in before or _sig(run_copy, p) != before[p]]
    assert written, "export wrote nothing"
    for p in written:  # only the plan's own F part, and bit-equal to native
        assert p.split("/")[6].upper() == f_part.upper()
        n, r = _read(native, p), _read(run_copy, p)
        assert np.array_equal(n["times"], r["times"]) and np.array_equal(n["values"], r["values"]), p
    for p, sig in before.items():  # other F parts untouched; nothing pruned
        assert p in after
        if p.split("/")[6].upper() != f_part.upper():
            assert _sig(run_copy, p) == sig, p


@needs_oracle
def test_oracle_dss7_plan_derives_nothing_and_export_is_refused():
    table = X.compare_native(
        _oracle("baselines/BE_p19/c1a/BaldEagleDamBrk.p19.hdf"),
        _oracle("baselines/BE_p19/c1a/BaldEagleDamBrk.dss"),
    )
    assert set(table["status"]) == {"not_derived"}  # 2D/SA families are not derived by this release
    with pytest.raises(ValueError, match="allow_unverified"):
        X.export(_oracle("baselines/BE_p19/c1a/BaldEagleDamBrk.p19.hdf"),
                 _oracle("baselines/BE_p19/c1a/BaldEagleDamBrk.dss"))
