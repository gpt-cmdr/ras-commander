"""Validate submitted engine receipts and build the interim equivalence table."""

import argparse
from collections import defaultdict
from hashlib import sha256
import json
import math
from pathlib import Path
import sys

from jsonschema import Draft202012Validator

ROOT = Path(__file__).resolve().parents[1]
DIRECTORY = ROOT / "docs" / "engine-equivalence"
SUBMISSIONS = DIRECTORY / "submissions"
TRACKING = ROOT / "engine-equivalence-interim.md"
STAGES = {
    "geometry": ("Geometry preprocess", "ras-commander-fast-preprocess", {"geometry_hdf"}),
    "precompute": ("Plan pre-compute", "ras-commander-fast-precompute",
                   {"plan_hdf", "boundary_sidecar", "execution_sidecar"}),
    "unsteady": ("Unsteady solve", "ras-commander-fast-unsteady", {"results_hdf"}),
}
STATUS = {
    "bitwise": "✅ bitwise",
    "L1": "✅ L1",
    "L2": "🟢 L2",
    "partial": "🟡 partial",
    "native_incomplete": "🟡 native incomplete",
    "refused": "⛔ refused",
    "mismatch": "❌ mismatch",
    "in_progress": "⏳ in progress",
    "not_run": "⬜ not run",
    "out_of_scope": "➖ out of scope",
}
PRIORITY = {"7.0.2": 0, "6.6.0": 1, "6.4.1": 2}


def _strict_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Receipt has a duplicate JSON member")
    return result


def _invalid_constant(_):
    raise ValueError("Receipt numbers must be finite")


def read_receipt(path, validator):
    data = json.loads(path.read_bytes(), object_pairs_hook=_strict_object, parse_constant=_invalid_constant)
    error = next(validator.iter_errors(data), None)
    if error:
        # Avoid printing unexpected user-provided strings.
        raise ValueError(f"Receipt violates schema keyword {error.validator}")
    _validate_evidence(data)
    # Use canonical bytes so Windows Git line-ending conversion preserves receipt identity.
    raw = (json.dumps(data, indent=2, sort_keys=True, allow_nan=False) + "\n").encode("utf-8")
    filename = (
        f"{data['model']['sha256'][:16]}-{data['stage']}-{sha256(raw).hexdigest()[:12]}.json"
    )
    return data, filename, raw


def _validate_evidence(data):
    status, stage = data["status"], data["stage"]
    _, engine, expected = STAGES[stage]
    if data["engine"]["name"] != engine:
        raise ValueError("Engine does not match the stage")
    unevaluated = status in {"not_run", "in_progress", "out_of_scope"}
    observed = (data["engine"]["version"], data["engine"]["sha256"])
    if (unevaluated and any(observed)) or (not unevaluated and not all(observed)):
        raise ValueError("Engine identity does not match execution status")

    native = data["hecras"]
    if (not native["version"] or not native["ras_sha256"]) and (
        not unevaluated or native["version"] is not None or native["ras_sha256"] is not None
    ):
        raise ValueError("A run requires complete native runtime identity")
    if data["engine"]["version"] == "unreported" and stage != "unsteady":
        raise ValueError("Only the legacy fast-unsteady CLI can omit its version")

    model = data["model"]
    if sha256(json.dumps(model["input_sha256"], sort_keys=True).encode()).hexdigest() != model["sha256"]:
        raise ValueError("Model fingerprint does not match the input hashes")
    if bool(data["refusal_keys"]) != (status == "refused"):
        raise ValueError("Refusal keys and status are inconsistent")

    if ("native_issue" in data) != (status == "native_incomplete"):
        raise ValueError("Native completion status and issue code are inconsistent")

    rows = data["differences"]
    keys = {(row["artifact"], row["path_sha256"]) for row in rows}
    roles = {role for role, _ in keys}
    if len(keys) != len(rows):
        raise ValueError("Duplicate artifact/path in comparison evidence")
    if data["files_compared"] != len(roles):
        raise ValueError("File count and evidence disagree")
    noncomparison = unevaluated or status in {"refused", "native_incomplete"}
    if roles != (set() if noncomparison else expected):
        raise ValueError("Comparison evidence does not cover the expected artifacts")

    for row in rows:
        delta, limit = row["max_abs_diff"], row["abs_tolerance"]
        if any(value is not None and not math.isfinite(value) for value in (delta, limit)):
            raise ValueError("Receipt numbers must be finite")
        if row["artifact"].endswith("_sidecar") and (
            set(row["issues"]) - {"values"} or delta is not None or limit is not None
            or row["path_sha256"] != sha256(b"/").hexdigest()
        ):
            raise ValueError("Sidecar evidence must describe an exact byte comparison")
        if "dataset_name" in row and not {"missing_reference", "missing_candidate"} & set(row["issues"]):
            raise ValueError("Standard dataset names identify missing paths")
        if "within_tolerance" in row["issues"] and (delta is None or limit is None or delta > limit):
            raise ValueError("L2 evidence needs a measured difference within its tolerance")
    issues = {issue for row in rows for issue in row["issues"]}
    mismatch = bool(issues - {"volatile", "within_tolerance", "coverage"})
    if mismatch != (status == "mismatch"):
        raise ValueError("Mismatch status and issue codes are inconsistent")
    if status == "bitwise" and issues:
        raise ValueError("Bitwise receipts cannot report differences")
    if status == "L1" and issues - {"volatile"}:
        raise ValueError("L1 receipts allow only documented volatile differences")
    if status == "L2" and ("within_tolerance" not in issues or "coverage" in issues):
        raise ValueError("L2 receipts must document a difference and complete coverage")
    if status == "partial" and ("coverage" not in issues or stage != "geometry"):
        raise ValueError("Partial receipts need a geometry coverage issue")


def _cell(evidence):
    if not evidence:
        return STATUS["not_run"]
    states = {data["status"] for _, data in evidence}
    title = STATUS[next(iter(states))] if len(states) == 1 else STATUS["partial"]
    links = []
    for filename, data in evidence:
        label = " ".join(filter(None, (STATUS[data["status"]], data["engine"]["version"])))
        for row in data["differences"]:
            if "dataset_name" in row and "missing_candidate" in row["issues"]:
                kind = "dataset alias" if row["object_kind"] == "dataset_alias" else "dataset"
                label += f" · missing {kind} {row['dataset_name']}"
        links.append(f"[{label}](docs/engine-equivalence/submissions/{filename})")
    return f"{title} · {', '.join(links)}"


def render_tracking(submissions):
    groups = defaultdict(lambda: defaultdict(list))
    for filename, data in sorted(submissions):
        native = data["hecras"]
        identity = sha256(json.dumps(native, sort_keys=True).encode()).hexdigest()
        key = (data["model"]["sha256"], native["version"] or "unknown", identity)
        groups[key][data["stage"]].append((filename, data))

    lines = [
        "# Interim engine equivalence tracking", "",
        "Generated from validated submissions. Each row identifies a model fingerprint and a native runtime.",
        "Each cell links to the receipts for that stage and runtime.", "",
        " · ".join(STATUS.values()), "",
        "| Model fingerprint | HEC-RAS | Geometry preprocess | Plan pre-compute | Unsteady solve |",
        "| --- | --- | --- | --- | --- |",
    ]
    order = lambda key: (PRIORITY.get(key[1], 3), key[1], key[0], key[2])
    for (model, version, runtime) in sorted(groups, key=order):
        stages = groups[model, version, runtime]
        cells = [_cell(stages.get(stage)) for stage in STAGES]
        lines.append(f"| {model[:16]} | {version} ({runtime[:12]}) | " + " | ".join(cells) + " |")
    if not groups:
        lines.extend(("", "No receipts have been submitted."))
    return "\n".join(lines) + "\n"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--add", type=Path, metavar="RECEIPT", help="validate and stage a new receipt")
    parser.add_argument("--check", action="store_true", help="check the tracked interim table")
    args = parser.parse_args(argv)
    if args.check and args.add:
        parser.error("--check and --add are mutually exclusive")

    schema = json.loads((DIRECTORY / "receipt.schema.json").read_text(encoding="utf-8"))
    Draft202012Validator.check_schema(schema)
    validator = Draft202012Validator(schema)
    try:
        submissions = []
        for path in sorted(SUBMISSIONS.iterdir()):
            if path.name == ".gitkeep" and path.is_file() and not path.stat().st_size:
                continue
            if path.suffix != ".json" or not path.is_file() or path.is_symlink():
                raise ValueError("Submissions can contain only regular JSON receipt files")
            data, filename, _ = read_receipt(path, validator)
            if path.name != filename:
                raise ValueError("Receipt filename must match its content and stage")
            submissions.append((filename, data))
        if args.add:
            data, filename, raw = read_receipt(args.add, validator)
            if not any(name == filename for name, _ in submissions):
                with (SUBMISSIONS / filename).open("xb") as stream:
                    stream.write(raw)
                submissions.append((filename, data))
        table = render_tracking(submissions)
        if args.check:
            if TRACKING.read_text(encoding="utf-8") != table:
                raise ValueError("Interim table is stale. Regenerate it with this script")
        else:
            TRACKING.write_text(table, encoding="utf-8")
    except (OSError, ValueError) as error:
        print(f"Receipt validation failed: {error}", file=sys.stderr)
        return 1
    print(f"Validated {len(submissions)} engine receipts")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
