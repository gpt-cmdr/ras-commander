"""The solver tag of a Rust run in the plan description, and the project DSS file.

The CLI and native preprocessing are replaced by stand-ins. No HEC-RAS or
fast-unsteady executable runs.
"""

import importlib
import json
import logging
import os
import stat
import subprocess
from pathlib import Path
from types import SimpleNamespace

import h5py
import pytest

from ras_commander import RasCmdr, RasExamples, RasPlan, init_ras_project
from ras_commander.RasCurrency import RasCurrency
from ras_commander.RasPreprocess import RasPreprocess

fu = importlib.import_module("ras_commander.RasFastUnsteady")

PLAN = "04"
#: What the stand-in engine writes to a DSS file.
RECORDS = b"|records of this run"
#: The tag of ``_receipt()``, in the format of the engine's Compute Messages.
QUALIFIED = (
    "[ras-commander-fast-unsteady 0.7.0 | solver=mkl | target=host | "
    "physics=hecras-702 | tier=L1]"
)
RESIDENT = (
    "[ras-commander-fast-unsteady 0.7.0 | solver=gpu-amg-vram | "
    "target=cuda-resident | physics=hecras-702 | tier=unqualified (EXPERIMENTAL)]"
)


def _receipt(*, solver="mkl", target="host", tier="L1", **more):
    return {
        "producer": "ras-commander-fast-unsteady 0.7.0",
        "engine_report": {"solver": solver, "accuracy_tier": tier},
        "provenance": {
            "physics": "hecras-702",
            "linear_solver": solver,
            "execution_target": target,
        },
        "corrections": [],
        **more,
    }


def _resident_receipt():
    key = "solver.gpu_dw_vram"
    return _receipt(
        solver="gpu-amg-vram",
        target="cuda-resident",
        tier="unqualified",
        corrections=[f"unqualified feature used: {key}"],
        unqualified_features_used=[key],
    )


class FakeCli:
    """Solve like the engine, with ``receipt`` as the variable part of its report."""

    def __init__(self, receipt, *, omits_dss=False, dss=None, during_solve=None):
        self.receipt, self.omits_dss, self.calls = receipt, omits_dss, []
        #: DSS file the engine writes, as the ``.b##`` spells it.
        self.dss, self.during_solve = dss, during_solve

    def argv(self, command):
        return next(argv for argv in self.calls if argv[1] == command)

    def run(self, argv, **_kwargs):
        self.calls.append(argv)
        if argv[1] == "--help":
            flags = "[--qualified-only] [--no-dss] [--follow-ras-exactly]"
            return subprocess.CompletedProcess(argv, 0, flags, "")
        entries = (
            [{"family": "dss_output", "output": "x", "requests": [], "reason": "no"}]
            if self.omits_dss
            else []
        )
        report = {
            "omitted_outputs": {
                "schema": fu.OMITTED_OUTPUTS_SCHEMA,
                "entries": entries,
                "unchecked": [],
            }
        }
        if argv[1] == "capabilities":
            report.update(schema="fast-unsteady-capabilities/v1", verdict="supported")
        else:
            assert argv[1] == "solve"
            with h5py.File(argv[argv.index("--out") + 1], "w") as hdf:
                hdf.create_group(fu._UNSTEADY).attrs[fu._PRODUCER] = "test"
                hdf[f"{fu._BASE_SERIES}/2D Flow Areas/A/Water Surface"] = [1.0, 2.0]
            if self.dss and "--no-dss" not in argv:
                # Like the engine: add to a file that is there, or make one.
                path = Path(argv[argv.index("--out") + 1]).parent / self.dss
                old = path.read_bytes() if path.exists() else b""
                path.write_bytes(old + RECORDS)
            if self.during_solve:
                self.during_solve()
            report.update(
                self.receipt,
                schema="fast-unsteady-solve/v1",
                verdict="written",
                solution="computed",
            )
        code = 4 if entries else 0
        return subprocess.CompletedProcess(argv, code, json.dumps(report), "")


@pytest.fixture
def sidecar():
    """What the ``.b##`` says about the DSS file."""
    return {"write": "T", "dss": "Out.dss"}


@pytest.fixture
def project(tmp_path, monkeypatch, sidecar):
    folder = RasExamples.extract_project(
        "JunctionHydraulics", output_path=tmp_path / "src"
    )

    def preprocess(number, *, ras_object, **_kwargs):
        stem = Path(ras_object.project_folder) / f"{ras_object.project_name}.p{number}"
        paths = [Path(f"{stem}.{end}") for end in ("tmp.hdf", "b04", "x04")]
        for path in paths:
            path.write_bytes(b"bundle")
        name = sidecar["dss"].format(folder=ras_object.project_folder)
        paths[1].write_text(f"  Write DSS File  =  {sidecar['write']}\n{name}\n")
        return SimpleNamespace(
            elapsed_seconds=0.1,
            signal_source="test",
            full_result_copied=False,
            tmp_hdf_path=paths[0],
            b_file_path=paths[1],
            x_file_path=paths[2],
            error=None,
        )

    monkeypatch.setattr(RasPreprocess, "preprocess_plan", staticmethod(preprocess))
    monkeypatch.setattr(
        RasCmdr,
        "inspect_plan_processes",
        staticmethod(
            lambda *a, **k: SimpleNamespace(complete=True, matched=[], to_dict=dict)
        ),
    )
    return init_ras_project(folder, "7.0", ras_object="new")


@pytest.fixture
def run(project, tmp_path, monkeypatch):
    """Run the plan with a receipt, in place unless a destination is given."""
    executable = tmp_path / "fast-unsteady.exe"
    executable.write_bytes(b"not run")
    monkeypatch.setattr(fu, "_resolve_cli", lambda _executable: executable)
    monkeypatch.delenv(fu._LIBM, raising=False)

    def compute(receipt, **options):
        cli = receipt if isinstance(receipt, FakeCli) else FakeCli(receipt)
        monkeypatch.setattr(
            fu,
            "subprocess",
            SimpleNamespace(run=cli.run, TimeoutExpired=subprocess.TimeoutExpired),
        )
        return RasCmdr.compute_plan(PLAN, ras_object=project, engine="rust", **options)

    return compute


def _plan(project, folder=None):
    folder = Path(folder or project.project_folder)
    return folder / f"{project.project_name}.p{PLAN}"


def _outside_description(data):
    """The bytes of a plan file without its description block."""
    begin, end = b"BEGIN DESCRIPTION:\r\n", b"END DESCRIPTION:\r\n"
    if begin not in data:
        return data
    head, tail = data.split(begin)
    return head + tail.split(end)[1]


def _describe(project, text):
    assert RasPlan.update_plan_description(PLAN, text, ras_object=project)


def _warnings(caplog):
    return [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]


def test_qualified_run_appends_the_tag_and_keeps_the_description(project, run):
    text = "100-yr event, existing conditions\n\n  - n = 0.035 (channel)\nReviewed by QA"
    _describe(project, text)
    before = _plan(project).read_bytes()

    result = run(_receipt())

    assert result.success, result.execution_details
    assert result.execution_details["plan_description_tag"] == QUALIFIED
    assert RasPlan.read_plan_description(PLAN, project) == f"{text}\n{QUALIFIED}"
    after = _plan(project).read_bytes()
    assert after == before.replace(
        b"Reviewed by QA\r\n", b"Reviewed by QA\r\n" + QUALIFIED.encode() + b"\r\n"
    )
    row = project.plan_df.set_index("plan_number").loc[PLAN]
    assert QUALIFIED in row["description"]


def test_plan_without_a_description_gets_one(project, run):
    plan = _plan(project)
    plan.write_bytes(_outside_description(plan.read_bytes()))
    before = plan.read_bytes()
    assert run(_receipt()).success
    assert RasPlan.read_plan_description(PLAN, project) == QUALIFIED
    assert _outside_description(plan.read_bytes()) == before


def test_experimental_run_says_so(project, run):
    _describe(project, "Notes")
    assert run(_resident_receipt()).success
    assert RasPlan.read_plan_description(PLAN, project) == f"Notes\n{RESIDENT}"


@pytest.mark.parametrize("follow", [False, True])
def test_redone_steps_tag_uses_reported_tier_even_with_strict_options(project, run, follow):
    # The receipt is authoritative even if the requested settings suggest otherwise.
    receipt = _receipt(tier="unqualified")
    receipt["engine_report"]["accuracy_tier_cap"] = {"feature": "steps.redone"}
    cli = FakeCli(receipt, omits_dss=True)
    mtime = _plan(project).stat().st_mtime_ns

    result = run(
        cli, rust_qualified_only=True, rust_no_dss=True, rust_follow_ras_exactly=follow
    )

    assert result.success, result.execution_details
    for command in ("capabilities", "solve"):
        argv = cli.argv(command)
        assert argv.count("--qualified-only") == 1
        assert argv.count("--no-dss") == 1
        assert argv.count("--follow-ras-exactly") == (follow and command == "solve")
    assert result.execution_details["unqualified_features_used"] == []
    assert result.execution_details["run_with_warning"] == []
    tag = QUALIFIED.replace("tier=L1", "tier=unqualified (EXPERIMENTAL)")
    assert result.execution_details["plan_description_tag"] == tag
    assert tag in RasPlan.read_plan_description(PLAN, project).splitlines()
    assert _plan(project).stat().st_mtime_ns == mtime


def test_rerun_replaces_the_tag_in_place(project, run):
    _describe(project, "First line")
    assert run(_receipt()).success
    # The engineer writes on below the tag.
    _describe(project, f"{RasPlan.read_plan_description(PLAN, project)}\nLast line")

    for receipt, tag in ((_resident_receipt(), RESIDENT), (_receipt(), QUALIFIED)):
        for _ in range(2):
            assert run(receipt).success
            assert RasPlan.read_plan_description(PLAN, project) == (
                f"First line\n{tag}\nLast line"
            )


def test_destination_run_tags_only_the_copied_plan(project, run, tmp_path):
    _describe(project, "Notes")
    before = _plan(project).read_bytes()
    result = run(_receipt(), dest_folder=tmp_path / "run")
    assert result.success, result.execution_details
    assert _plan(project).read_bytes() == before
    copied = _plan(project, tmp_path / "run")
    assert RasPlan.read_plan_description(copied, project) == f"Notes\n{QUALIFIED}"


def test_failed_run_writes_no_tag(project, run):
    before = _plan(project).read_bytes()
    result = run(FakeCli(_receipt(), omits_dss=True))
    assert not result.success
    assert "plan_description_tag" not in result.execution_details
    assert _plan(project).read_bytes() == before


def test_tagged_plan_is_not_newer_than_its_results(project, run):
    plan = _plan(project)
    before = plan.stat().st_mtime_ns
    assert run(_receipt()).success
    assert QUALIFIED.encode() in plan.read_bytes()
    assert plan.stat().st_mtime_ns == before
    files = RasCurrency.get_plan_input_files(PLAN, project)
    result = RasCurrency.get_plan_hdf_path(PLAN, project)
    assert files["plan"].stat().st_mtime_ns <= result.stat().st_mtime_ns


def test_code_page_characters_survive_everywhere_in_the_plan(project, run):
    plan = _plan(project)
    _describe(project, "NOTES")
    title = next(x for x in plan.read_bytes().split(b"\r\n") if x.startswith(b"Plan Title="))
    data = plan.read_bytes().replace(b"NOTES", b"Skew 30\xb0 \x96 \x93as built\x94")
    data = data.replace(title, title + b" 5\xb0")
    plan.write_bytes(data)

    assert RasPlan.read_plan_description(PLAN, project) == (
        "Skew 30\N{DEGREE SIGN} \N{EN DASH} "
        "\N{LEFT DOUBLE QUOTATION MARK}as built\N{RIGHT DOUBLE QUOTATION MARK}"
    )
    assert run(_receipt()).success
    end = b"END DESCRIPTION:"
    assert plan.read_bytes() == data.replace(end, QUALIFIED.encode() + b"\r\n" + end)


def test_read_only_plan_is_a_warning(project, run, caplog):
    plan = _plan(project)
    before = plan.read_bytes()
    plan.chmod(stat.S_IREAD)
    try:
        with caplog.at_level(logging.WARNING):
            result = run(_receipt())
        assert result.success, result.execution_details
        assert result.execution_details["plan_description_tag"] is None
        assert plan.read_bytes() == before
        assert any("read-only" in message for message in _warnings(caplog))
        assert not [r for r in caplog.records if r.levelno > logging.WARNING]
    finally:
        plan.chmod(stat.S_IREAD | stat.S_IWRITE)


def test_missing_plan_is_a_warning(project, tmp_path, caplog):
    _plan(project).unlink()
    with caplog.at_level(logging.WARNING):
        tag = fu._tag_plan_description(PLAN, project, project.project_folder, _receipt())
    assert tag is None
    assert any("no plan file beside" in message for message in _warnings(caplog))


@pytest.mark.parametrize("raises", [False, True])
def test_failed_write_restores_the_plan(project, run, caplog, monkeypatch, raises):
    plan = _plan(project)
    before = plan.read_bytes()

    def broken(*_args, **_kwargs):
        plan.write_bytes(b"half")
        if raises:
            raise RuntimeError("disk full")
        return False

    monkeypatch.setattr(RasPlan, "update_plan_description", staticmethod(broken))
    with caplog.at_level(logging.WARNING):
        result = run(_receipt())
    assert result.success, result.execution_details
    assert result.execution_details["plan_description_tag"] is None
    assert plan.read_bytes() == before
    assert any("Could not update the solver tag" in m for m in _warnings(caplog))


@pytest.mark.parametrize(
    ("marker", "broken"),
    [
        (b"END DESCRIPTION:\r\n", b""),
        (b"BEGIN DESCRIPTION:", b"BEGIN DESCRIPTION::"),
        (b"END DESCRIPTION:", b"END DESCRIPTION::"),
    ],
)
def test_malformed_description_block_is_left_alone(project, caplog, marker, broken):
    plan = _plan(project)
    _describe(project, "Notes")
    data = plan.read_bytes().replace(marker, broken)
    plan.write_bytes(data)
    with caplog.at_level(logging.WARNING):
        tag = fu._tag_plan_description(PLAN, project, project.project_folder, _receipt())
    assert tag is None
    assert plan.read_bytes() == data
    assert any("malformed" in message for message in _warnings(caplog))


@pytest.mark.parametrize(
    ("receipt", "tag"),
    [
        (_receipt(), QUALIFIED),
        (_receipt(tier="L2"), QUALIFIED.replace("L1", "L2")),
        (
            _receipt(tier="unqualified"),
            QUALIFIED.replace("L1", "unqualified (EXPERIMENTAL)"),
        ),
        (
            _receipt(corrections=["a correction"]),
            QUALIFIED.replace("L1", "unqualified (EXPERIMENTAL)"),
        ),
        (
            _receipt(truncated_hours=2.0),
            QUALIFIED.replace("L1", "unqualified (EXPERIMENTAL)"),
        ),
        (
            _receipt(unqualified_features_used=["event.wind"]),
            QUALIFIED.replace("L1", "L1 (EXPERIMENTAL)"),
        ),
        (_receipt(solver="a]\nb | c"), QUALIFIED.replace("mkl", "a b c")),
        (
            {},
            "[ras-commander-fast-unsteady unknown | solver=unknown | target=unknown | "
            "physics=unknown | tier=unqualified (EXPERIMENTAL)]",
        ),
    ],
)
def test_tag_text(receipt, tag):
    assert fu._solver_tag(receipt) == tag


@pytest.mark.parametrize(
    ("description", "expected"),
    [
        ("", "NEW"),
        (" \n", "NEW"),
        ("a\n\n", "a\n\n\nNEW"),
        (f"a\n{QUALIFIED}\nb", "a\nNEW\nb"),
        (f"a\n  {RESIDENT} my note\nb", "a\n  NEW my note\nb"),
        (f"{QUALIFIED}\na\n{RESIDENT}\nb", "NEW\na\nb"),
        (f"{QUALIFIED}\n{RESIDENT} my note", "NEW\nmy note"),
        # Text about the engine is not a tag.
        ("ras-commander-fast-unsteady ran", "ras-commander-fast-unsteady ran\nNEW"),
        ("[ras-commander-fast-map 1]", "[ras-commander-fast-map 1]\nNEW"),
        (
            "[ras-commander-fast-unsteady results: see memo]",
            "[ras-commander-fast-unsteady results: see memo]\nNEW",
        ),
    ],
)
def test_placement(description, expected):
    assert fu._tagged_description(description, "NEW") == expected


def test_no_dss_is_passed_only_on_request(run, tmp_path):
    default = FakeCli(_receipt())
    assert run(default, dest_folder=tmp_path / "default").success
    assert not any("--no-dss" in argv for argv in default.calls)

    explicit = FakeCli(_receipt())
    assert run(explicit, dest_folder=tmp_path / "off", rust_no_dss=False).success
    assert not any("--no-dss" in argv for argv in explicit.calls)


def test_no_dss_reaches_both_commands_and_accepts_the_omission(run, tmp_path):
    cli = FakeCli(_receipt(), omits_dss=True)
    result = run(cli, dest_folder=tmp_path / "run", rust_no_dss=True)
    assert result.success, result.execution_details
    for command in ("capabilities", "solve"):
        assert cli.argv(command).count("--no-dss") == 1
    omitted = result.execution_details["omitted_outputs"]
    assert omitted["accepted"] == ["dss_output/x"]


def test_no_dss_given_twice_is_passed_once(run, tmp_path):
    cli = FakeCli(_receipt())
    assert run(
        cli, dest_folder=tmp_path / "run", rust_no_dss=True, rust_extra_args=["--no-dss"]
    ).success
    assert cli.argv("solve").count("--no-dss") == 1


def test_no_dss_is_checked(project, run):
    with pytest.raises(TypeError, match="no_dss must be a bool"):
        run(_receipt(), rust_no_dss="yes")
    with pytest.raises(ValueError, match="rust_no_dss"):
        RasCmdr.compute_plan(PLAN, ras_object=project, rust_no_dss=True)


def _dss(project):
    return Path(project.project_folder) / "Out.dss"


def _no_leftovers(folder):
    return not any(
        p.name.endswith(".tmp") or ".recovery-" in p.name for p in Path(folder).iterdir()
    )


@pytest.mark.parametrize("in_place", [True, False])
def test_new_dss_file_lands_beside_the_results(project, run, tmp_path, in_place):
    options = {} if in_place else {"dest_folder": tmp_path / "run"}
    result = run(FakeCli(_receipt(), dss="Out.dss"), **options)
    assert result.success, result.execution_details
    folder = Path(project.project_folder) if in_place else tmp_path / "run"
    assert (folder / "Out.dss").read_bytes() == RECORDS
    assert (folder / f"{project.project_name}.p{PLAN}.hdf").is_file()
    assert Path(result.execution_details["project_dss_file"]) == folder / "Out.dss"
    assert _dss(project).exists() is in_place
    assert _no_leftovers(folder)


@pytest.mark.parametrize("in_place", [True, False])
def test_other_records_of_the_dss_file_are_kept(project, run, tmp_path, in_place):
    _dss(project).write_bytes(b"inflow of the model")
    options = {} if in_place else {"dest_folder": tmp_path / "run"}
    result = run(FakeCli(_receipt(), dss="Out.dss"), **options)
    assert result.success, result.execution_details
    folder = Path(project.project_folder) if in_place else tmp_path / "run"
    assert (folder / "Out.dss").read_bytes() == b"inflow of the model" + RECORDS
    if not in_place:
        assert _dss(project).read_bytes() == b"inflow of the model"
    assert _no_leftovers(folder)


def test_bundle_that_names_the_dss_file_by_its_full_path(project, run, sidecar):
    """Native preprocessing of an in-place run works in a scratch copy."""
    sidecar["dss"] = str(Path("{folder}") / "Out.dss")
    _dss(project).write_bytes(b"inflow")
    named = []

    class Engine(FakeCli):
        def run(self, argv, **kwargs):
            if argv[1] == "solve":
                self.dss = fu._dss_file_name(next(Path(argv[2]).parent.glob("*.b04")))
                named.append(Path(self.dss))
            return super().run(argv, **kwargs)

    result = run(Engine(_receipt()))
    assert result.success, result.execution_details
    assert named[0].is_absolute() and named[0].parent != _dss(project).parent
    assert _dss(project).read_bytes() == b"inflow" + RECORDS


@pytest.mark.parametrize("case", ["no writer", "no_dss", "not requested"])
def test_dss_file_is_untouched_when_none_is_written(project, run, sidecar, case):
    _dss(project).write_bytes(b"inflow")
    before = _dss(project).stat().st_mtime_ns
    if case == "not requested":
        sidecar["write"] = "F"
    cli = FakeCli(_receipt(), dss="Out.dss" if case == "no_dss" else None)
    result = run(cli, rust_no_dss=case == "no_dss")
    assert result.success, result.execution_details
    assert result.execution_details.get("project_dss_file") is None
    assert _dss(project).read_bytes() == b"inflow"
    assert _dss(project).stat().st_mtime_ns == before


@pytest.mark.parametrize("accept", [None, ["dss_output"]])
def test_dss_file_changed_during_the_solve_is_not_replaced(project, run, caplog, accept):
    _dss(project).write_bytes(b"inflow")
    cli = FakeCli(
        _receipt(),
        dss="Out.dss",
        during_solve=lambda: _dss(project).write_bytes(b"edited meanwhile"),
    )
    with caplog.at_level(logging.WARNING):
        result = run(cli, rust_accept_omitted_outputs=accept)
    assert _dss(project).read_bytes() == b"edited meanwhile"
    hdf = Path(project.project_folder) / f"{project.project_name}.p{PLAN}.hdf"
    assert result.success is hdf.exists() is bool(accept)
    if accept:
        assert any("changed during the Rust run" in m for m in _warnings(caplog))
    else:
        assert "changed during the Rust run" in result.execution_details["failure_detail"]


@pytest.mark.parametrize("before", [None, b"inflow"])
def test_dss_file_is_restored_if_the_results_cannot_be_published(
    project, run, monkeypatch, before
):
    if before:
        _dss(project).write_bytes(before)
    seen = []

    def refuse(*_args, **_kwargs):
        seen.append(_dss(project).read_bytes())
        return False, {"failure_detail": "disk full"}

    monkeypatch.setattr(
        RasCmdr, "_publish_plan_artifacts_transaction", staticmethod(refuse)
    )
    result = run(FakeCli(_receipt(), dss="Out.dss"))
    assert not result.success
    assert seen == [(before or b"") + RECORDS]
    assert _dss(project).exists() is bool(before)
    if before:
        assert _dss(project).read_bytes() == before
    assert _no_leftovers(project.project_folder)


def test_failed_dss_restore_keeps_original_after_scratch_cleanup(
    project, run, monkeypatch, caplog
):
    target = _dss(project)
    target.write_bytes(b"original")
    older = target.with_name("Out.dss.recovery-older.bak")
    older.write_bytes(b"older")

    def refuse(*_args, **_kwargs):
        def fail_restore(*args):
            raise OSError("restore failed")

        monkeypatch.setattr(fu, "_copy_over", fail_restore)
        return False, {"failure_detail": "HDF publication failed"}

    monkeypatch.setattr(RasCmdr, "_publish_plan_artifacts_transaction", staticmethod(refuse))
    with caplog.at_level(logging.ERROR):
        result = run(FakeCli(_receipt(), dss="Out.dss"))

    assert not result.success
    assert target.read_bytes() == b"original" + RECORDS
    assert older.read_bytes() == b"older"
    (backup,) = set(target.parent.glob("Out.dss.recovery-*.bak")) - {older}
    assert backup.read_bytes() == b"original"
    assert str(backup) in caplog.text


@pytest.mark.skipif(os.name != "nt", reason="Windows read-only file semantics")
def test_read_only_dss_replacement_leaves_no_temporary_copy(tmp_path):
    target, source = tmp_path / "Out.dss", tmp_path / "new.dss"
    target.write_bytes(b"original")
    source.write_bytes(RECORDS)
    target.chmod(stat.S_IREAD)
    try:
        with pytest.raises(PermissionError):
            fu._copy_over(source, target)
        assert target.read_bytes() == b"original"
        assert _no_leftovers(tmp_path)
    finally:
        target.chmod(stat.S_IREAD | stat.S_IWRITE)


def test_dss_replacement_preserves_target_mode(tmp_path, monkeypatch):
    target, source = tmp_path / "Out.dss", tmp_path / "new.dss"
    target.write_bytes(b"original")
    target.chmod(0o600)
    expected = stat.S_IMODE(target.stat().st_mode)
    source.write_bytes(RECORDS)
    # Windows exposes only the read-only bit. Check the mode copy there too.
    copied = []
    copymode = fu.shutil.copymode

    def copy_mode(old, new):
        copied.append(old)
        copymode(old, new)

    monkeypatch.setattr(fu.shutil, "copymode", copy_mode)
    fu._copy_over(source, target)
    assert copied == [target]
    assert stat.S_IMODE(target.stat().st_mode) == expected
    assert target.read_bytes() == RECORDS
    assert _no_leftovers(tmp_path)


@pytest.mark.parametrize(
    ("text", "name"),
    [
        ("  Write DSS File        =        T\r\nMuncie.dss\r\nNext\r\n", "Muncie.dss"),
        ("Write DSS File=T\n C:\\a b\\x.DSS \n", "C:\\a b\\x.DSS"),
        ("Write DSS File=F\nMuncie.dss\n", None),
        ("Write DSS File=T\nHydrograph Interval=1HOUR\n", None),
        ("Write DSS File=T", None),
        ("bundle", None),
    ],
)
def test_dss_file_name(tmp_path, text, name):
    path = tmp_path / "Model.b04"
    path.write_bytes(text.encode())
    assert fu._dss_file_name(path) == name


def test_space_after_the_tag_is_kept(project, run):
    plan = _plan(project)
    _describe(project, f"{RESIDENT}\nNOTES")
    before = plan.read_bytes().replace(b"NOTES\r\n", b"Notes  \r\n\r\n \r\n")
    plan.write_bytes(before)
    assert run(_receipt()).success
    assert plan.read_bytes() == before.replace(RESIDENT.encode(), QUALIFIED.encode())


def test_plan_whose_times_cannot_be_set_is_not_changed(project, caplog, monkeypatch):
    plan = _plan(project)
    before = plan.read_bytes()

    def refuse(*_args, **_kwargs):
        raise PermissionError("not the owner")

    monkeypatch.setattr(fu.os, "utime", refuse)
    with caplog.at_level(logging.WARNING):
        tag = fu._tag_plan_description(PLAN, project, project.project_folder, _receipt())
    assert tag is None
    assert plan.read_bytes() == before
    assert any("not the owner" in message for message in _warnings(caplog))


def test_description_outside_the_code_page_is_kept(project):
    plan = _plan(project)
    _describe(project, "NOTES")
    plan.write_bytes(plan.read_bytes().replace(b"NOTES", b"Skew 30\xb0"))
    text = "Skew 30\N{DEGREE SIGN}, \N{GREEK SMALL LETTER ALPHA} = 1"
    _describe(project, text)
    assert RasPlan.read_plan_description(PLAN, project) == text
