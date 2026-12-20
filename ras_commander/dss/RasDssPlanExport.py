"""
RasDssPlanExport - host-side export of plan HDF results into the plan's DSS file.

Native HEC-RAS appends hydrograph and profile records to the DSS file named by
the plan's ``DSS File=`` key. An engine that solves into the plan HDF only (for
example the fast unsteady engine) leaves those records unwritten. This class
derives the records from the HDF ``Output Blocks`` and writes them through
ras-commander-fast-dss (``write_batch``); it contains no DSS encoder or format
code.

Scope (verified against retained HEC-RAS 7.0 native runs, see the PR record):

* ``xs_hydrograph`` - 1D cross-section ``STAGE`` and ``FLOW`` regular time
  series from ``DSS Hydrograph Output/Unsteady Time Series/Cross Sections``.
  Records are bit-equal to native on the verified plans.

Everything else native writes (``FLOW-CUM``, instantaneous and envelope profile
paired data, structure, breach, SA-connection, BC-line and storage-area
series) is **not derived** by this release; ``compare_native`` reports those
native records as ``not_derived`` so the gap is visible. Nothing is
approximated.

Behaviour contract of ``export``:

* opt-in; nothing calls it implicitly;
* writes only into an existing DSS file (the run-folder copy; the caller owns
  that choice) and never creates one;
* every record written carries the plan's own F part; records of other F parts
  and same-F records this export does not produce are never touched or pruned;
* a series already in the file is replaced, not merged, so a shorter re-run
  leaves none of the earlier run's values behind. This needs an engine with the
  ``write_ts_replace_mode`` feature (0.3.0 or later); with an older one the export of an existing
  series is refused. A series the file does not hold yet needs no such feature;
* stored blocks of an exported series that the new run does not reach (an
  earlier run in other months) are refused, or kept and reported with
  ``keep_other_blocks=True``; nothing is deleted;
* refuses a locked file (``DssLockedError``) and an unverified DSS version
  unless ``allow_unverified=True``.

Usage:
    from ras_commander import RasDssPlanExport

    table = RasDssPlanExport.compare_native("Plan.p04.hdf", "native/Plan.dss")
    report = RasDssPlanExport.export("run/Plan.p04.hdf", "run/Plan.dss")

List of Functions:
    get_plan_f_part() - The plan Short Identifier used as the DSS F part
    derive_records() - Records derivable from the plan HDF (no file written)
    export() - Write derived records into an existing DSS file
    compare_native() - Record-by-record comparison with a native DSS file
"""

from __future__ import annotations

import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

import numpy as np
import pandas as pd

from ..Decorators import log_call
from ..LoggingConfig import get_logger
from . import _backend

logger = get_logger(__name__)

PathLike = Union[str, Path]

_BLOCKS = "Results/Unsteady/Output/Output Blocks"

#: HEC regular-interval names native writes in DSS6 files, by interval seconds.
_INTERVALS = {
    60: "1MIN", 120: "2MIN", 180: "3MIN", 240: "4MIN", 300: "5MIN", 360: "6MIN",
    600: "10MIN", 720: "12MIN", 900: "15MIN", 1200: "20MIN", 1800: "30MIN",
    3600: "1HOUR", 7200: "2HOUR", 10800: "3HOUR", 14400: "4HOUR", 21600: "6HOUR",
    28800: "8HOUR", 43200: "12HOUR", 86400: "1DAY",
}

#: (HDF dataset, DSS C part, HDF unit text -> DSS units). Unknown units refuse.
_XS_VARIABLES = (
    ("Water Surface", "STAGE", {"Feet": "ft", "ft": "ft"}),
    ("Flow", "FLOW", {"cfs": "cfs"}),
)

#: DSS versions whose 1D hydrograph records were measured against native.
_VERIFIED_DSS_VERSIONS = (6,)

FAMILIES = ("xs_hydrograph",)

#: ras-commander-fast-dss FEATURES flag for ``write_batch(mode="replace")`` (0.3.0 and later).
REPLACE_FEATURE = "write_ts_replace_mode"

COMPARISON_COLUMNS = [
    "pathname", "family", "status", "n_values", "n_diff", "max_abs_diff", "detail",
]


def _fast_dss():
    """The engine module, requiring the ``write_batch`` capability."""
    dc = _backend.require_native_feature("write_batch", "batched DSS record writes")
    return dc


def _series_key(pathname: str) -> Tuple[str, ...]:
    """A series pathname without its D part (the block date), case-insensitive."""
    parts = pathname.upper().split("/")
    return tuple(parts[1:4] + parts[5:7])


def _stored_blocks(dc, dss_path: Path, records: List[Dict[str, Any]]) -> List[str]:
    """Pathnames in ``dss_path`` that are blocks of a series in ``records``."""
    wanted = {_series_key(r["pathname"]) for r in records}
    with dc.open(str(dss_path)) as f:
        return [p for p in f.catalog()["pathname"] if _series_key(p) in wanted]


def _blocks_not_rewritten(dc, stored: List[str], records: List[Dict[str, Any]], version: int) -> List[str]:
    """The ``stored`` blocks that writing ``records`` does not touch.

    Block boundaries are the engine's: the records are written to a scratch file
    and its catalog gives the blocks.
    """
    with tempfile.TemporaryDirectory() as tmp:
        scratch = Path(tmp) / "blocks.dss"
        dc.create(scratch, version=version)
        dc.write_batch(scratch, [r["write"] for r in records], version=version)
        with dc.open(str(scratch)) as f:
            touched = {p.upper() for p in f.catalog()["pathname"]}
    return [p for p in stored if p.upper() not in touched]


def _unsupported_record_error():
    """The engine's unsupported-record error, resolved at call time.

    Importing it at module load would import ras-commander-fast-dss whenever
    ``ras_commander.dss`` is imported, including on the Java path.
    """
    try:
        from ras_commander_fast_dss.exceptions import DssUnsupportedRecordError

        return DssUnsupportedRecordError
    except ImportError:  # pragma: no cover - engine absent; callers fail earlier
        return ValueError


def _text(value: Any) -> str:
    if isinstance(value, (bytes, np.bytes_)):
        return bytes(value).decode("latin-1")
    return str(value)


def _parse_stamp(raw: Any) -> np.datetime64:
    """Parse an HDF time stamp; end-of-day ``24:00:00``/``2400`` is the next day's midnight."""
    from ..hdf._stored_data import _observation_datetime

    return np.datetime64(_observation_datetime(_text(raw)), "s")


def _interval_name(times: np.ndarray) -> str:
    if len(times) < 2:
        raise ValueError("a regular DSS series needs at least two time stamps")
    steps = np.unique(np.diff(times).astype("timedelta64[s]").astype(np.int64))
    if len(steps) != 1:
        raise ValueError(
            f"hydrograph time axis is not regular (steps in seconds: {steps[:5].tolist()})"
        )
    name = _INTERVALS.get(int(steps[0]))
    if name is None:
        raise ValueError(f"no standard HEC interval name for a {int(steps[0])} s step")
    return name


def _derive_xs_hydrograph(f, f_part: str) -> List[Dict[str, Any]]:
    root = f[_BLOCKS]["DSS Hydrograph Output"]["Unsteady Time Series"]
    if "Cross Sections" not in root:
        return []
    group = root["Cross Sections"]
    times = np.array([_parse_stamp(x) for x in root["Time Date Stamp"][:]])
    interval = _interval_name(times)
    attrs = group["Cross Section Attributes"][:]
    out: List[Dict[str, Any]] = []
    for dataset, c_part, unit_map in _XS_VARIABLES:
        if dataset not in group:
            continue
        ds = group[dataset]
        unit_text = _text(ds.attrs.get("Variable Units", ""))
        if unit_text not in unit_map:
            raise ValueError(
                f"Cross Sections/{dataset}: HDF unit {unit_text!r} has no verified DSS "
                f"units mapping (known: {sorted(unit_map)}); refusing to guess"
            )
        data = ds[:].astype(np.float32)
        if data.shape != (len(times), len(attrs)):
            raise ValueError(f"Cross Sections/{dataset}: shape {data.shape} does not match the time axis")
        for j, row in enumerate(attrs):
            river, reach = _text(row["River"]).strip(), _text(row["Reach"]).strip()
            station = _text(row["Station"]).strip()
            pathname = f"/{river} {reach}/{station}/{c_part}//{interval}/{f_part}/"
            out.append({
                "family": "xs_hydrograph",
                "variable": c_part,
                "pathname": pathname,
                "write": {
                    "kind": "timeseries",
                    "pathname": pathname,
                    "values": np.ascontiguousarray(data[:, j]),
                    "times": times,
                    "units": unit_map[unit_text],
                    "data_type": "INST-VAL",
                },
            })
    return out


def _same_values(a: np.ndarray, b: np.ndarray) -> np.ndarray:
    return (a == b) | (np.isnan(a) & np.isnan(b))


def _metadata_problems(a: Dict[str, Any], b: Dict[str, Any], name_a: str, name_b: str) -> List[str]:
    """Differences between two stored records other than their times and values."""
    problems = [
        f"{attr}: {name_a} {a[attr]!r} {name_b} {b[attr]!r}"
        for attr in ("units", "data_type", "record_type", "interval_seconds")
        if str(a[attr]).upper() != str(b[attr]).upper()
    ]
    if a["values"].dtype != b["values"].dtype:
        problems.append(f"dtype: {name_a} {a['values'].dtype} {name_b} {b['values'].dtype}")
    return problems


def _native_family(pathname: str) -> str:
    parts = pathname.split("/")
    c_part = parts[3].upper()
    if c_part.startswith("LOCATION-") or c_part.startswith("MAX ") or c_part.startswith("MIN "):
        return "profile"
    if c_part == "FLOW-CUM":
        return "xs_flow_cum"
    if parts[2] and parts[2][0].isdigit() and c_part in ("STAGE", "FLOW"):
        return "xs_hydrograph"
    return "structure_or_area_series"


class RasDssPlanExport:
    """Static namespace: derive, export and compare plan-HDF DSS records."""

    FAMILIES = FAMILIES

    @staticmethod
    @log_call
    def get_plan_f_part(plan_hdf: PathLike) -> str:
        """Return the plan Short Identifier stored in the plan HDF (the DSS F part)."""
        import h5py

        with h5py.File(str(plan_hdf), "r") as f:
            attrs = f["Plan Data/Plan Information"].attrs
            if "Plan ShortID" not in attrs:
                raise KeyError(f"{plan_hdf}: Plan Data/Plan Information has no 'Plan ShortID'")
            f_part = _text(attrs["Plan ShortID"]).strip()
        if not f_part or "/" in f_part:
            raise ValueError(f"unusable plan Short Identifier {f_part!r}")
        return f_part

    @staticmethod
    @log_call
    def derive_records(
        plan_hdf: PathLike,
        *,
        f_part: Optional[str] = None,
        families: Optional[Sequence[str]] = None,
    ) -> List[Dict[str, Any]]:
        """Derive the DSS records this release can produce from a plan HDF.

        Returns one dict per record: ``family``, ``variable``, ``pathname`` and
        ``write`` (the ``write_batch`` item). The F part is the plan Short
        Identifier unless ``f_part`` overrides it. Nothing is written.
        """
        import h5py

        families = tuple(families) if families is not None else FAMILIES
        unknown = [x for x in families if x not in FAMILIES]
        if unknown:
            raise ValueError(f"unknown record families {unknown}; available: {list(FAMILIES)}")
        f_part = f_part or RasDssPlanExport.get_plan_f_part(plan_hdf)
        records: List[Dict[str, Any]] = []
        with h5py.File(str(plan_hdf), "r") as f:
            if "xs_hydrograph" in families:
                records += _derive_xs_hydrograph(f, f_part)
        paths = [r["pathname"].upper() for r in records]
        if len(set(paths)) != len(paths):
            raise ValueError("derived records contain duplicate pathnames; refusing to write")
        return records

    @staticmethod
    @log_call
    def export(
        plan_hdf: PathLike,
        dss_file: PathLike,
        *,
        families: Optional[Sequence[str]] = None,
        allow_unverified: bool = False,
        keep_other_blocks: bool = False,
    ) -> pd.DataFrame:
        """Write the derived records into an existing DSS file (the run-folder copy).

        Records always carry the Short Identifier stored in the plan HDF, so an
        export cannot replace another plan's records.

        DSS stores a regular series in blocks (one month for hourly data, one day
        for data finer than 15 minutes). Every block the export writes holds this
        run's values only. That needs ras-commander-fast-dss 0.3.0 or later (the
        ``write_ts_replace_mode`` feature) when the file already holds the series;
        the merge of older engines would keep the earlier run's values after the
        end of a shorter run, so the export is refused instead.

        Args:
            plan_hdf: Plan HDF holding the solve's ``Output Blocks``.
            dss_file: Existing DSS6 or DSS7 file. It is modified in place and not
                checked to be a copy; pass a copy to preserve the original. It is
                never created, and other F parts and same-F records this export
                does not produce are left untouched.
            families: Subset of ``FAMILIES``; default is all of them.
            allow_unverified: Permit a DSS version whose output was not measured
                against native (DSS7 for 1D hydrograph records).
            keep_other_blocks: The file may hold blocks of an exported series that
                this run does not reach, for example the later months of a longer
                earlier run. False refuses to export; True leaves those blocks in
                place and reports each with status ``kept``.

        Returns:
            pandas.DataFrame: One row per record written (status ``written``), then
                one row per block kept, with columns ``pathname``, ``family`` and
                ``status``.

        Raises:
            FileNotFoundError: ``dss_file`` does not exist.
            ValueError: The DSS version is unverified and ``allow_unverified`` is
                False, the plan HDF data cannot be mapped to DSS records, or the
                file holds other blocks of an exported series and
                ``keep_other_blocks`` is False.
            DssCapabilityError: The file already holds an exported series and the
                installed engine cannot replace it. Also a ``NotImplementedError``;
                catch that base when the class was imported before the engine loaded.
            ras_commander_fast_dss.exceptions.DssLockedError: HEC software holds
                the file.
        """
        dc = _fast_dss()
        dss_path = Path(dss_file)
        if not dss_path.is_file():
            raise FileNotFoundError(f"DSS file not found (export never creates one): {dss_path}")
        signature = dc.file_signature(dss_path)
        version = int(signature["version"])
        if version not in _VERIFIED_DSS_VERSIONS and not allow_unverified:
            raise ValueError(
                f"{dss_path.name} is DSS{version}; 1D hydrograph export was measured against "
                f"native on DSS{list(_VERIFIED_DSS_VERSIONS)} only. Pass allow_unverified=True "
                "to write anyway."
            )
        lock = dc.lock_status(dss_path)
        if lock.get("locked"):
            from ras_commander_fast_dss.exceptions import DssLockedError

            raise DssLockedError(
                f"{dss_path} is locked by HEC software ({lock.get('reasons')})",
                reasons=tuple(lock.get("reasons", ())), path=str(dss_path),
            )
        records = RasDssPlanExport.derive_records(plan_hdf, families=families)
        f_used = RasDssPlanExport.get_plan_f_part(plan_hdf)
        for rec in records:
            if rec["pathname"].split("/")[6] != f_used:  # internal invariant
                raise AssertionError(f"record outside the plan F part: {rec['pathname']}")
        kept: List[str] = []
        if records:
            replace = _backend.native_feature(REPLACE_FEATURE)
            stored = _stored_blocks(dc, dss_path, records)
            if stored and not replace:
                from . import _errors

                raise _errors.get("DssCapabilityError")(
                    f"{dss_path.name} already holds {len(stored)} block(s) of the exported series "
                    f"(first: {stored[0]}), and the installed ras-commander-fast-dss cannot replace "
                    f"them (feature {REPLACE_FEATURE!r} is not in ras_commander_fast_dss.FEATURES). "
                    "Its merge would keep an earlier run's values beyond this run's end. Nothing was "
                    "written. Upgrade with 'pip install -U ras-commander-fast-dss' (0.3.0 includes it), or export "
                    "into a copy of the DSS file that does not hold this plan's records."
                )
            if stored:
                kept = _blocks_not_rewritten(dc, stored, records, version)
            if kept and not keep_other_blocks:
                raise ValueError(
                    f"{dss_path.name} holds {len(kept)} block(s) of the exported series that this run "
                    f"does not reach (first: {kept[0]}); they would stay beside the new values. Nothing "
                    "was written. Export into a copy of the DSS file without this plan's records, or "
                    "pass keep_other_blocks=True to keep them."
                )
            # Without the feature the file holds none of these series, so a plain
            # write has nothing to merge with.
            mode = {"mode": "replace"} if replace else {}
            dc.write_batch(dss_path, [r["write"] for r in records], version=version, **mode)
            if kept:
                logger.warning("Kept %d DSS block(s) of the exported series that this run does not reach", len(kept))
        logger.info("Exported %d DSS records (DSS%d) to %s", len(records), version, dss_path.name)
        return pd.DataFrame(
            [{"pathname": r["pathname"], "family": r["family"], "status": "written"} for r in records]
            + [{"pathname": p, "family": _native_family(p), "status": "kept"} for p in kept],
            columns=["pathname", "family", "status"],
        )

    @staticmethod
    @log_call
    def compare_native(
        plan_hdf: PathLike,
        native_dss: PathLike,
        *,
        f_part: Optional[str] = None,
        families: Optional[Sequence[str]] = None,
        work_dir: Optional[PathLike] = None,
        pre_run_dss: Optional[PathLike] = None,
    ) -> pd.DataFrame:
        """Compare derived records with the plan's records in a native DSS file.

        The derived records are written to a scratch DSS file of the native file's
        version (never to ``native_dss``), then every record is read back through
        the same reader and compared: values and times bit-equal, plus units,
        ``data_type``, interval, record type and dtype. Native records of the plan
        F part that this release does not derive are reported as ``not_derived``.

        Args:
            plan_hdf: Plan HDF holding the solve's ``Output Blocks``.
            native_dss: DSS file written by the native HEC-RAS run. It is only read.
            f_part: F part override; default is the plan Short Identifier.
            families: Subset of ``FAMILIES``; default is all of them.
            work_dir: Existing folder for the scratch DSS file; default is the
                system temporary folder.
            pre_run_dss: The native file as it was before the run, used to
                identify records left by an earlier run.

        Returns:
            pandas.DataFrame: One row per DSS block, with ``COMPARISON_COLUMNS``.
                ``status`` is one of ``match``, ``mismatch``, ``missing_native``
                (derived block, not in native), ``missing_derived`` (native block
                of a derived record that the export did not produce),
                ``stale_preexisting`` (native-only block whose times, values and
                metadata equal ``pre_run_dss``: left by an earlier run, or
                rewritten with the same content) or ``not_derived`` (native record this
                release does not derive). ``max_abs_diff`` is NaN when every
                unequal pair has a non-finite value.
        """
        dc = _fast_dss()
        native_path = Path(native_dss)
        version = int(dc.file_signature(native_path)["version"])
        f_used = f_part or RasDssPlanExport.get_plan_f_part(plan_hdf)
        records = RasDssPlanExport.derive_records(plan_hdf, f_part=f_used, families=families)
        rows: List[Dict[str, Any]] = []
        with tempfile.TemporaryDirectory(dir=None if work_dir is None else str(work_dir)) as tmp:
            scratch = Path(tmp) / f"derived_v{version}.dss"
            dc.create(scratch, version=version)
            if records:
                dc.write_batch(scratch, [r["write"] for r in records], version=version)
            with dc.open(str(scratch)) as derived, dc.open(str(native_path)) as native:
                native_cat = native.catalog()
                native_paths = {
                    p.upper(): p for p in native_cat["pathname"] if p.split("/")[6].upper() == f_used.upper()
                }
                derived_paths = {
                p.upper(): p
                for p in derived.catalog()["pathname"]
                if p.split("/")[6].upper() == f_used.upper()
                }
                groups = {tuple(k.split("/")[1:4] + [k.split("/")[5]]) for k in derived_paths}
                stale = set()
                if pre_run_dss is not None:
                    unsupported = _unsupported_record_error()
                    with dc.open(str(pre_run_dss)) as before:
                        for pre_path in before.catalog()["pathname"]:
                            key = pre_path.upper()
                            if key not in native_paths or key.split("/")[6] != f_used.upper():
                                continue
                            try:
                                a = before.read_record_arrays(pre_path)
                                b = native.read_record_arrays(native_paths[key])
                            except unsupported:  # paired data: not part of this release
                                continue
                            if (not _metadata_problems(a, b, "pre-run", "native")
                                    and np.array_equal(a["times"], b["times"])
                                    and a["values"].shape == b["values"].shape
                                    and bool(np.all(_same_values(a["values"].astype(np.float64),
                                                                 b["values"].astype(np.float64))))):
                                stale.add(key)
                for key, dpath in derived_paths.items():
                    npath = native_paths.get(key)
                    row = {"pathname": dpath, "family": _native_family(dpath), "n_values": 0,
                           "n_diff": 0, "max_abs_diff": 0.0, "detail": ""}
                    if npath is None:
                        rows.append({**row, "status": "missing_native"})
                        continue
                    d, n = derived.read_record_arrays(dpath), native.read_record_arrays(npath)
                    problems = _metadata_problems(d, n, "derived", "native")
                    nvals = len(n["values"])
                    diff = 0
                    max_abs = 0.0
                    if not np.array_equal(d["times"], n["times"]):
                        problems.append("times differ")
                    elif d["values"].shape == n["values"].shape:
                        dv = d["values"].astype(np.float64)
                        nv = n["values"].astype(np.float64)
                        bad = ~_same_values(dv, nv)
                        diff = int(bad.sum())
                        if diff:
                            finite = bad & np.isfinite(dv) & np.isfinite(nv)
                            max_abs = float(np.max(np.abs(dv[finite] - nv[finite]))) if finite.any() else float("nan")
                            problems.append(f"{diff} of {nvals} values differ")
                    else:
                        problems.append("value count differs")
                    rows.append({**row, "n_values": nvals, "n_diff": diff, "max_abs_diff": max_abs,
                                 "status": "mismatch" if problems else "match",
                                 "detail": "; ".join(problems)})
                for key, npath in native_paths.items():
                    if key in derived_paths:
                        continue
                    group = tuple(key.split("/")[1:4] + [key.split("/")[5]])
                    if key in stale:
                        rows.append({"pathname": npath, "family": _native_family(npath),
                                     "status": "stale_preexisting", "n_values": 0, "n_diff": 0,
                                     "max_abs_diff": 0.0,
                                     "detail": "identical to the pre-run file"
                                     + ("; native block of a derived record" if group in groups else "")})
                    elif group in groups:
                        rows.append({"pathname": npath, "family": _native_family(npath),
                                     "status": "missing_derived", "n_values": 0, "n_diff": 0,
                                     "max_abs_diff": 0.0, "detail": "native block of a derived record"})
                    else:
                        rows.append({"pathname": npath, "family": _native_family(npath),
                                     "status": "not_derived", "n_values": 0, "n_diff": 0,
                                     "max_abs_diff": 0.0, "detail": "no derivation in this release"})
        return pd.DataFrame(rows, columns=COMPARISON_COLUMNS)
