"""Runs that share a destination folder never clear each other's files (#930).

Every writer that clears a destination holds an operating-system lease keyed to
the folder, from before the clear until it has published. The concurrent runs
here are real processes on real files. The engine is a double at the launcher
boundary; nothing runs HEC-RAS.
"""

# ruff: noqa: F811  (pytest fixture imported from test_fast_unsteady_run_guards)
from __future__ import annotations

import errno
import importlib
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from ras_commander import RasCmdr, RasPermutation, RasUtils
from ras_commander.RasPrj import RasPrj

from test_fast_unsteady_run_guards import _fake_pipeline, _run as _run_rust, source  # noqa: F401

try:
    from ras_commander import _destination_lease as dl
except ImportError:  # the behavior tests also run on code without the lease
    dl = None

rascmdr_module = importlib.import_module("ras_commander.RasCmdr")
ROOT = Path(__file__).resolve().parents[1]
_POPEN = subprocess.Popen  # the compute double replaces subprocess.Popen


def _project(folder: Path, name: str) -> Path:
    """A two-plan HEC-RAS text project."""
    folder.mkdir(parents=True)
    files = {
        "prj": f"Proj Title={name}\nCurrent Plan=p01\nEnglish Units\nGeom File=g01\n"
               "Unsteady File=u01\nPlan File=p01\nPlan File=p02\n",
        "g01": "Geom Title=geometry\nProgram Version=6.60\n",
        "u01": "Flow Title=flow\nProgram Version=6.60\n",
    }
    for number in ("01", "02"):
        files[f"p{number}"] = (
            f"Plan Title=plan {number}\nProgram Version=6.60\nShort Identifier=p{number}\n"
            "Simulation Date=01JAN2020,0000,01JAN2020,0100\nGeom File=g01\nFlow File=u01\n"
            "Run HTab= 1\nRun UNet= 1\n"
        )
    for suffix, text in files.items():
        (folder / f"{name}.{suffix}").write_bytes(text.replace("\n", "\r\n").encode())
    return folder


def _open(folder: Path) -> RasPrj:
    ras = RasPrj()
    executable = folder.parent / "Ras.exe"
    executable.write_bytes(b"not run")
    ras.initialize(folder, executable, load_results_summary=False)
    ras.ras_version = "6.6"
    return ras


def _fake_engine(patch: pytest.MonkeyPatch, during_run=lambda folder: None) -> list:
    """Replace the HEC-RAS launch. ``during_run(folder)`` runs while it would compute."""
    from types import SimpleNamespace

    from _plan_hdf_doubles import write_minimal_plan_hdf
    from ras_commander.RasTcu import RasTcu, TcuStatus

    launched = []

    class Launcher:
        pid = 2468
        returncode = 0

        def __init__(self, argv, **kwargs):
            words = argv.split('"') if isinstance(argv, str) else map(str, argv)
            self.plan = Path(next(word for word in words if word.endswith((".p01", ".p02"))))
            launched.append(self.plan)

        def wait(self, timeout=None):
            during_run(self.plan.parent)
            write_minimal_plan_hdf(Path(f"{self.plan}.hdf"))
            return 0

        def poll(self):
            return 0

        def kill(self):
            pass

    patch.setattr(RasTcu, "status", staticmethod(
        lambda **kwargs: TcuStatus(True, "test", None, None, "simulated-accepted")))
    patch.setattr(rascmdr_module.subprocess, "Popen", Launcher)
    patch.setattr(RasCmdr, "_launcher_create_time", staticmethod(lambda pid: 1.0))
    patch.setattr(RasCmdr, "_confirm_plan_solver_quiescence", staticmethod(lambda *a: True))
    patch.setattr(RasCmdr, "_destination_promotion_process_gate",
                  staticmethod(lambda *a, **k: (True, {})))
    patch.setattr(RasCmdr, "inspect_plan_processes", staticmethod(
        lambda *a, **k: SimpleNamespace(complete=True, matched=[], to_dict=lambda: {})))
    return launched


def _compute(api: str, ras: RasPrj, dest: Path, overwrite: bool = True):
    if api == "compute_plan":
        return RasCmdr.compute_plan("01", ras_object=ras, dest_folder=dest,
                                    overwrite_dest=overwrite, dialog_watchdog=False)
    if api == "compute_parallel":
        return RasCmdr.compute_parallel("01", max_workers=1, ras_object=ras, dest_folder=dest,
                                        overwrite_dest=overwrite)
    if api == "compute_parallel_in_place":
        return RasCmdr.compute_parallel("01", max_workers=1, ras_object=ras)
    assert api == "compute_test_mode"
    prefix = f"{Path(ras.project_folder).name} "
    assert dest.name.startswith(prefix)
    return RasCmdr.compute_test_mode("01", ras_object=ras, overwrite_dest=overwrite,
                                     dest_folder_suffix=dest.name[len(prefix):])


def _child_main(api: str, project: str, dest: str) -> None:
    """Run one compute in this process; pause inside the engine until told to go on."""
    def during_run(folder):
        (folder / "in-use.txt").write_text(api, encoding="utf-8")
        print(f"running {os.getpid()}", flush=True)
        if sys.stdin.readline().strip() == "crash":
            os._exit(9)
        print(f"intact {(folder / 'in-use.txt').is_file()}", flush=True)

    with pytest.MonkeyPatch.context() as patch:
        _fake_engine(patch, during_run)
        result = _compute(api, _open(Path(project)), Path(dest))
    ok = all(result.values()) if hasattr(result, "values") else bool(result)
    print(f"finished {ok}", flush=True)


class _Run:
    """A compute in another process, paused while its engine runs."""

    def __init__(self, api: str, project: Path, dest: Path):
        code = ("import sys; sys.path[:0] = sys.argv[1:3]; import test_destination_lease as t; "
                "t._child_main(*sys.argv[3:])")
        self.log = project.parent / f"child-{time.monotonic_ns()}.log"
        with self.log.open("w") as stderr:
            self.process = _POPEN(
                [sys.executable, "-c", code, str(ROOT), str(ROOT / "tests"), api,
                 str(project), str(dest)],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=stderr, text=True,
            )

    def expect(self, word: str) -> str:
        for line in self.process.stdout:
            if line.startswith(word):
                return line.split()[1]
        raise AssertionError(f"child ended without {word!r}: {self.log.read_text()[-3000:]}")

    def tell(self, word: str) -> None:
        self.process.stdin.write(f"{word}\n")
        self.process.stdin.flush()

    def __enter__(self):
        self.expect("running")
        return self

    def __exit__(self, *exc_info):
        if self.process.poll() is None:
            self.process.kill()
        self.process.communicate()


def _lease_files(folder: Path) -> list:
    return sorted(p.name for p in folder.rglob("*.ras-commander-dest.lock"))


def _failure(api: str, ras: RasPrj, dest: Path) -> str:
    """Run ``api``, which must refuse ``dest``; return the reported reason."""
    if api == "compute_plan":
        result = _compute(api, ras, dest)
        assert result.success is False
        assert result.execution_details["failure_stage"] == "destination_lease"
        assert result.execution_details["calculation_attempted"] is False
        return result.execution_details["failure_detail"]
    with pytest.raises(RuntimeError) as caught:
        _compute(api, ras, dest)
    return str(caught.value)


# --- concurrent processes ----------------------------------------------------------


@pytest.mark.parametrize("second", ["compute_plan", "compute_parallel", "compute_test_mode"])
@pytest.mark.parametrize("first", ["compute_plan", "compute_test_mode"])
def test_shared_destination_of_two_projects_is_refused_before_deletion(
    first, second, tmp_path, monkeypatch
):
    # compute_test_mode derives its folder from the project folder's name, so
    # project folders "Run" and "Run A" can both arrive at "Run A B".
    names = {"compute_test_mode": "Run", "compute_plan": "alpha"}
    alpha = _project(tmp_path / names[first], "Alpha")
    beta = _project(
        tmp_path / ("Run A" if second == "compute_test_mode" else "beta"), "Beta")
    dest = tmp_path / "Run A B"
    launched = _fake_engine(monkeypatch)

    with _Run(first, alpha, dest) as run:
        before = {p: p.read_bytes() for p in sorted(dest.rglob("*")) if p.is_file()}
        assert dest / "Alpha.prj" in before
        beta_ras = _open(beta)

        reason = _failure(second, beta_ras, dest)

        assert "is in use by" in reason and "nothing was deleted" in reason
        assert f"RasCmdr.{first}" in reason
        assert launched == []
        assert {p: p.read_bytes() for p in sorted(dest.rglob("*")) if p.is_file()} == before
        run.tell("continue")
        assert run.expect("intact") == "True"
        assert run.expect("finished") == "True"
        run.process.wait(60)

    # The first run is over, so the same request now succeeds.
    assert _lease_files(tmp_path) == []
    assert _compute(second, beta_ras, dest)
    assert launched
    assert _lease_files(tmp_path) == []


def test_native_and_rust_runs_refuse_each_others_destination(source, tmp_path, monkeypatch):
    """The Rust route on a public example project, against native runs of another project."""
    alpha = _project(tmp_path / "alpha", "Alpha")
    dest = tmp_path / "shared"
    launched = _fake_engine(monkeypatch)
    reasons = []
    _fake_pipeline(monkeypatch, during_solve=lambda: reasons.extend(
        _failure(api, _open(alpha), dest) for api in ("compute_plan", "compute_parallel")))

    with _Run("compute_plan", alpha, dest) as run:
        refused = _run_rust(source, dest, overwrite_dest=True)
        assert refused.success is False
        assert refused.execution_details["failure_stage"] == "staging"
        assert "is in use by RasCmdr.compute_plan" in refused.execution_details["failure_detail"]
        assert reasons == []
        run.tell("continue")
        assert run.expect("intact") == "True"
        run.process.wait(60)

    completed = _run_rust(source, dest, overwrite_dest=True)
    assert completed.success, completed.execution_details
    assert len(reasons) == 2 and all("engine='rust'" in reason for reason in reasons)
    assert launched == []
    assert (dest / f"{source.project_name}.prj").is_file()
    assert _lease_files(tmp_path) == []


def test_parallel_runs_of_one_project_do_not_clear_each_others_workers(tmp_path, monkeypatch):
    project = _project(tmp_path / "alpha", "Alpha")
    launched = _fake_engine(monkeypatch)
    worker = tmp_path / "alpha [Worker 1]"
    with _Run("compute_parallel_in_place", project, tmp_path / "unused") as run:
        assert (worker / "in-use.txt").is_file()

        assert "is in use by" in _failure("compute_parallel_in_place", _open(project), project)

        assert launched == []
        run.tell("continue")
        assert run.expect("intact") == "True"
        assert run.expect("finished") == "True"


def test_different_destinations_run_at_the_same_time(tmp_path, monkeypatch):
    alpha = _project(tmp_path / "alpha", "Alpha")
    beta = _project(tmp_path / "beta", "Beta")
    _fake_engine(monkeypatch)
    with _Run("compute_plan", alpha, tmp_path / "runs" / "one") as run:
        for api in ("compute_plan", "compute_parallel"):
            assert _compute(api, _open(beta), tmp_path / "runs" / "two"), api
        run.tell("continue")
        assert run.expect("finished") == "True"


def test_a_crashed_run_does_not_block_the_next_one(tmp_path, monkeypatch):
    alpha = _project(tmp_path / "alpha", "Alpha")
    beta = _project(tmp_path / "beta", "Beta")
    dest = tmp_path / "shared"
    _fake_engine(monkeypatch)
    with _Run("compute_plan", alpha, dest) as run:
        run.tell("crash")
        run.process.wait(60)
    assert _lease_files(tmp_path) == [".shared.ras-commander-dest.lock"]

    assert _compute("compute_plan", _open(beta), dest)

    assert (dest / "Beta.prj").is_file() and not (dest / "Alpha.prj").exists()
    assert _lease_files(tmp_path) == []


def test_a_folder_that_contains_a_used_destination_is_not_cleared(tmp_path, monkeypatch):
    alpha = _project(tmp_path / "alpha", "Alpha")
    beta = _project(tmp_path / "beta", "Beta")
    _fake_engine(monkeypatch)
    inner = tmp_path / "runs" / "one"
    with _Run("compute_plan", alpha, inner) as run:
        assert "is in use by" in _failure("compute_plan", _open(beta), tmp_path / "runs")
        assert "is in use by" in _failure("compute_plan", _open(beta), inner / "nested")
        assert (inner / "Alpha.prj").is_file()
        run.tell("continue")
        assert run.expect("intact") == "True"


_RACER = """
import sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from ras_commander import _destination_lease as dl
folder, wins = Path(sys.argv[2]), 0
print("ready", flush=True); sys.stdin.readline()
until = time.monotonic() + 6
while time.monotonic() < until:
    with dl.DestinationLease("racer") as lease:
        try:
            lease.acquire(folder, clearing=True)
        except dl.DestinationInUseError:
            continue
        (folder / "owner").mkdir(parents=True)  # fails if another run is inside
        time.sleep(0.002)
        (folder / "owner").rmdir()
        wins += 1
print(wins)
"""


def test_only_one_process_at_a_time_holds_the_lease(tmp_path):
    """Release deletes the lease file; a waiting process must not lock the deleted one."""
    racers = [
        _POPEN([sys.executable, "-c", _RACER, str(ROOT), str(tmp_path / "shared")],
               stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        for _ in range(4)
    ]
    for racer in racers:
        assert racer.stdout.readline().strip() == "ready"
    for racer in racers:
        racer.stdin.write("\n")
        racer.stdin.flush()
    outcomes = [racer.communicate(timeout=90) for racer in racers]
    assert [racer.returncode for racer in racers] == [0] * 4, outcomes
    wins = [int(out) for out, _ in outcomes]
    assert sum(wins) > 20 and sum(win > 0 for win in wins) > 1, wins


# --- within one process ------------------------------------------------------------


def test_nested_call_on_the_held_folder_fails_instead_of_deadlocking(tmp_path, monkeypatch):
    alpha, beta = _project(tmp_path / "alpha", "Alpha"), _project(tmp_path / "beta", "Beta")
    dest = tmp_path / "shared"
    nested = []

    def during_run(folder):
        if not nested:
            nested.append(None)
            nested[0] = _failure("compute_plan", _open(beta), dest)

    _fake_engine(monkeypatch, during_run)
    started = time.monotonic()
    result = _compute("compute_plan", _open(alpha), dest)
    assert result.success, result.execution_details["failure_detail"]
    assert "is in use by RasCmdr.compute_plan" in nested[0]
    assert time.monotonic() - started < 30
    assert (dest / "Alpha.prj").is_file()


@pytest.mark.parametrize("api", ["compute_plan", "compute_parallel", "compute_test_mode"])
@pytest.mark.parametrize("error", [OSError("disk full"), KeyboardInterrupt()], ids=["error", "interrupt"])
def test_lease_is_released_on_every_exception(api, error, tmp_path, monkeypatch):
    ras = _open(_project(tmp_path / "alpha", "Alpha"))
    dest = tmp_path / "alpha out"
    _fake_engine(monkeypatch)
    held = []

    def fail(*args, **kwargs):
        held.extend(_lease_files(tmp_path))
        raise error

    with monkeypatch.context() as patch:
        patch.setattr(rascmdr_module.shutil, "copytree", fail)
        try:
            assert not _compute(api, ras, dest)
        except type(error):
            pass
    assert held == [".alpha out.ras-commander-dest.lock"]
    assert _lease_files(tmp_path) == []
    assert dl._HELD == []
    assert _compute(api, ras, dest)


def test_native_clear_refuses_a_folder_where_results_are_being_published(tmp_path, monkeypatch):
    ras = _open(_project(tmp_path / "beta", "Beta"))
    dest = tmp_path / "shared"
    dest.mkdir()
    lock = dest / ".Alpha.ras-commander-promotion.lock"
    lock.write_text("another run", encoding="utf-8")
    _fake_engine(monkeypatch)
    for api in ("compute_plan", "compute_parallel"):
        assert lock.name in _failure(api, ras, dest)
        assert lock.is_file()
    assert _lease_files(tmp_path) == []


def test_copied_projects_do_not_inherit_locks(tmp_path):
    names = [".x.ras-commander-dest.lock", ".Alpha.ras-commander-promotion.lock", "Alpha.prj"]
    assert RasUtils.ignore_windows_reserved(tmp_path, names) == set(names[:2])


def test_generate_plans_checks_every_batch_folder_before_deleting_one(tmp_path):
    ras = _open(_project(tmp_path / "alpha", "Alpha"))
    old = [tmp_path / f"alpha_perms_00{index}" / "old.txt" for index in (1, 2)]
    for path in old:
        path.parent.mkdir()
        path.write_text("old", encoding="utf-8")
    parameters = RasPermutation.define_parameters({"n": [1.0, 2.0]})

    def generate():
        return RasPermutation.generate_plans(
            "01", parameters, lambda *a: None, max_plans_per_batch=1, ras_object=ras)

    with dl.DestinationLease("other") as other:
        other.acquire(old[1].parent, clearing=False)
        with pytest.raises(dl.DestinationInUseError, match="alpha_perms_002"):
            generate()
        assert all(path.is_file() for path in old)
    assert generate()["batches"] == 2
    assert not any(path.exists() for path in old)


def test_other_writers_refuse_a_leased_destination(tmp_path):
    from types import SimpleNamespace

    from ras_commander.geom.GeomProjection import GeomProjection
    from ras_commander.ras8 import Ras8Cmdr
    from ras_commander.subdomain import RasSubdomain

    project = _project(tmp_path / "alpha", "Alpha")
    dest = tmp_path / "shared"
    dest.mkdir()
    keep = dest / "keep.txt"
    keep.write_text("in use", encoding="utf-8")
    ras8 = SimpleNamespace(project_folder=project, check_initialized=lambda: None)
    writers = [
        lambda: Ras8Cmdr.prepare_destination(ras8, dest, overwrite_dest=True),
        lambda: Ras8Cmdr.compute_plan("p", dest, ras8, overwrite_dest=True),
        lambda: Ras8Cmdr.compute_project(dest, ras8, overwrite_dest=True),
        lambda: GeomProjection.reproject_model_geometry(
            project, "EPSG:26916", "EPSG:26917", dest, overwrite=True),
        lambda: RasSubdomain.apply_breakouts(
            SimpleNamespace(is_ready=True), dest, overwrite_dest=True),
    ]
    with dl.DestinationLease("other") as other:
        other.acquire(dest, clearing=False)
        for writer in writers:
            with pytest.raises(dl.DestinationInUseError):
                writer()
            assert keep.is_file()


# --- lease rules -------------------------------------------------------------------


def _refused(folder, clearing=True) -> bool:
    with dl.DestinationLease("second") as lease:
        try:
            lease.acquire(folder, clearing=clearing)
        except dl.DestinationInUseError:
            return True
    return False


def test_every_spelling_of_a_folder_is_the_same_lease(tmp_path, monkeypatch):
    from test_dest_folder_identity import _make_alias

    target = tmp_path / "Shared"
    target.mkdir()
    alias = tmp_path / "elsewhere" / "alias"
    alias.parent.mkdir()
    _make_alias(target, alias)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(dl, "_GRACE_SECONDS", 0.05)
    spellings = [target, alias, Path("Shared"), tmp_path / "x" / ".." / "Shared", f"{target}{os.sep}"]
    if os.name == "nt":
        spellings += [str(target).upper(), "\\\\?\\" + str(target)]
        drive, rest = os.path.splitdrive(target)
        unc = Path(f"\\\\localhost\\{drive[0]}$" + rest)
        if os.path.exists(unc):  # needs an administrative share
            spellings.append(unc)
    try:
        for first in spellings:
            with dl.DestinationLease("first") as lease:
                lease.acquire(first, clearing=True)
                for second in spellings:
                    assert _refused(second), (first, second)
            assert not _refused(first)
    finally:
        os.rmdir(alias) if os.name == "nt" else alias.unlink()


def test_nested_folders_conflict_only_when_one_run_clears(tmp_path):
    outer, inner = tmp_path / "runs", tmp_path / "runs" / "one"
    for held, held_clears, wanted, clears, expected in [
        (outer, True, inner, False, True),
        (outer, False, inner, True, True),
        (outer, False, inner, False, False),
        (inner, False, outer, True, True),
        (inner, True, tmp_path / "runs" / "two", True, False),
        (inner, True, tmp_path / "run", True, False),
    ]:
        with dl.DestinationLease("first") as lease:
            lease.acquire(held, clearing=held_clears)
            assert _refused(wanted, clears) is expected, (held, wanted, held_clears, clears)


def test_another_thread_is_refused_and_the_message_names_the_owner(tmp_path):
    folder = tmp_path / "shared"
    messages = []

    def second():
        try:
            dl.DestinationLease("second").acquire(folder, clearing=True)
        except dl.DestinationInUseError as exc:
            messages.append(str(exc))

    with dl.DestinationLease("first") as lease:
        lease.acquire(folder, clearing=True)
        record = json.loads(dl.destination_lease_path(folder).read_text(encoding="utf-8"))
        assert record["owner"] == "first" and record["pid"] == os.getpid()
        thread = threading.Thread(target=second)
        thread.start()
        thread.join(30)
    assert len(messages) == 1
    assert "first" in messages[0] and str(os.getpid()) in messages[0]


def test_file_system_without_locks_continues_with_a_warning(tmp_path, monkeypatch, caplog):
    def unsupported(fd, lock):
        raise OSError(errno.ENOLCK, "no locks")

    monkeypatch.setattr(dl, "_set_os_lock", unsupported)
    with caplog.at_level("WARNING"), dl.DestinationLease("run") as lease:
        lease.acquire(tmp_path / "shared", clearing=True)
    assert "without a destination lease" in caplog.text


def test_unopenable_lease_file_stops_only_runs_at_risk(tmp_path, monkeypatch):
    def denied(path, *args, **kwargs):
        raise PermissionError(errno.EACCES, "denied", str(path))

    folder = tmp_path / "shared"
    with monkeypatch.context() as patch:
        patch.setattr(dl, "_try_lock", denied)
        patch.setattr(dl, "_holder_of", lambda path: None)
        with dl.DestinationLease("run") as lease:
            with pytest.raises(dl.DestinationLeaseUnavailableError, match="nothing was deleted"):
                lease.acquire(folder, clearing=True)
            lease.acquire(folder, clearing=False)  # deletes nothing, and nobody can lease it
            dl.destination_lease_path(folder).touch()  # another user's lease
            with pytest.raises(dl.DestinationLeaseUnavailableError):
                lease.acquire(folder, clearing=False)


def test_a_drive_root_is_not_a_destination(tmp_path):
    with pytest.raises(ValueError, match="root"):
        dl.DestinationLease("run").acquire(tmp_path.anchor, clearing=True)
