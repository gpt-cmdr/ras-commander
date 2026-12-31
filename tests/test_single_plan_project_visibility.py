"""Other processes meet a project that a HEC-RAS 7.0.2+ launch has reduced (#1064).

A launch on 7.0.2 and later exposes one plan in the ``.prj`` for its duration.
These tests run ``RasCmdr.compute_plan`` in a real separate process on real
project files and check what this process, or a third one, sees meanwhile. Only
the HEC-RAS boundary is stubbed: the launcher, the license record and the
process inventory. No HEC-RAS behavior is qualified here.
"""

import contextlib
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

from ras_commander import RasCmdr, RasPlan, init_ras_project
from ras_commander import _single_plan_project as single_plan
from ras_commander.RasPrj import RasPrj
from ras_commander.RasTcu import RasTcu, TcuStatus
from ras_commander.geom.GeomPreprocessor import GeomPreprocessor

_POPEN = subprocess.Popen

PROJECT_BYTES = (
    b"Proj Title=R\xedo demo\r\n"
    b"Current Plan=p01\r\n"
    b"English Units\r\n"
    b"Geom File=g01\r\n"
    b"Unsteady File=u01\r\n"
    b"Plan File=p01\r\n"
    b"Plan File=p02\r\n"
    b"DSS File=dss\r\n"
)
PLAN = (
    "Plan Title=Plan {n}\r\nProgram Version=7.00\r\nShort Identifier=Plan{n}\r\n"
    "Simulation Date=01JAN2000,0000,02JAN2000,0000\r\nGeom File=g01\r\nFlow File=u01\r\n"
    "Computation Interval=1MIN\r\nWrite Detailed= 0\r\n"
)

# Runs in a child process: compute_plan is real, HEC-RAS is not.
_CHILD = '''
import importlib, json, os, sys, time
from pathlib import Path
from types import SimpleNamespace
from ras_commander import init_ras_project
from ras_commander import _single_plan_project as single_plan
from ras_commander.RasCmdr import RasCmdr
from ras_commander.RasPrj import RasPrj
from ras_commander.RasTcu import RasTcu, TcuStatus

module = importlib.import_module("ras_commander.RasCmdr")
folder, executable, plan, dest = sys.argv[1:5]
hold = sys.argv[5] == "hold"
launches = []

class FakeEngine:
    pid = 2468
    returncode = 0
    def __init__(self, argv, **kwargs):
        launches.append([kwargs["cwd"], (Path(kwargs["cwd"]) / "Demo.prj").read_bytes().decode("latin-1")])
        if hold:
            print("running", flush=True)
            if sys.stdin.readline().strip() == "crash":
                os._exit(3)
    def wait(self, timeout=None):
        return 0
    def poll(self):
        return 0
    def kill(self):
        pass

RasTcu.status = staticmethod(lambda **k: TcuStatus(True, "test", None, None, "simulated"))
single_plan._engine_process_records = lambda: []
module.subprocess.Popen = FakeEngine
RasCmdr._launcher_create_time = staticmethod(lambda pid: 1.0)
RasCmdr._confirm_plan_solver_quiescence = staticmethod(lambda *a, **k: True)
RasCmdr.inspect_plan_processes = staticmethod(lambda *a, **k: SimpleNamespace(complete=True, matched=[]))
RasCmdr._wait_for_async_plan_completion = staticmethod(lambda *a, **k: True)
RasCmdr._rasunsteady_process_running_for_tmp_hdf = staticmethod(lambda *a, **k: False)

ras = init_ras_project(folder, executable, ras_object=RasPrj(), hide_intro=True)
plans = list(ras.plan_df["plan_number"])
result = RasCmdr.compute_plan(plan, ras_object=ras, dest_folder=Path(dest) if dest else None,
                              force_rerun=True, verify=True, dialog_watchdog=False)
print("result " + json.dumps({
    "plans": plans, "success": result.success, "launches": launches,
    "stage": result.execution_details["failure_stage"],
    "detail": result.execution_details["failure_detail"]}), flush=True)
'''


@pytest.fixture
def project(tmp_path):
    folder = tmp_path / "Demo"
    folder.mkdir()
    (folder / "Demo.prj").write_bytes(PROJECT_BYTES)
    for number in ("01", "02"):
        (folder / f"Demo.p{number}").write_bytes(PLAN.format(n=number).encode())
    (folder / "Demo.g01").write_bytes(b"Geom Title=demo\r\n")
    (folder / "Demo.c01").write_bytes(b"geometry preprocessor cache")
    (folder / "Demo.u01").write_bytes(b"Flow Title=demo\r\n")
    return folder / "Demo.prj"


@pytest.fixture
def executable(tmp_path):
    path = tmp_path / "HEC-RAS" / "7.0.2" / "Ras.exe"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"synthetic ras executable")
    return path


def _start(prj, executable, plan, *, dest="", hold=False):
    environment = dict(os.environ, PYTHONPATH=str(Path(single_plan.__file__).parents[1]))
    return _POPEN(
        [sys.executable, "-c", _CHILD, str(prj.parent), str(executable), plan, str(dest),
         "hold" if hold else "run"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        text=True, env=environment,
    )


def _result(child, message=""):
    output, _ = child.communicate(message, timeout=120)
    lines = [line for line in output.splitlines() if line.startswith("result ")]
    assert lines, f"no result from the child process: {output!r}"
    return json.loads(lines[-1].removeprefix("result "))


@contextlib.contextmanager
def _running(prj, executable, plan="01"):
    """Another process computes ``plan``; its simulated engine is running."""
    child = _start(prj, executable, plan, hold=True)
    try:
        for line in child.stdout:
            if line.strip() == "running":
                break
        else:
            pytest.fail("the first run did not reach its launch")
        assert _plans(prj.read_bytes()) == [f"p{plan}"]  # reduced for that run
        yield child
    finally:
        if child.poll() is None:
            child.communicate("finish\n", timeout=120)


def _plans(data: bytes):
    return [line[10:].decode() for line in data.splitlines() if line.startswith(b"Plan File=")]


def _files(prj):
    return {p.name: p.read_bytes() for p in prj.parent.iterdir() if p.is_file()}


def _residue(prj):
    return [p.name for p in prj.parent.iterdir() if ".single-plan." in p.name]


def _init(prj, executable):
    return init_ras_project(prj.parent, executable, ras_object=RasPrj(), hide_intro=True)


def test_second_process_sees_every_plan_and_is_told_the_project_is_in_use(project, executable):
    with _running(project, executable) as first:
        before = _files(project)
        second = _result(_start(project, executable, "02"))

        assert second["plans"] == ["01", "02"]
        assert second["success"] is False and second["launches"] == []
        assert second["stage"] == "single_plan_project_guard"
        assert "for plan 01" in second["detail"] and "still running" in second["detail"]
        assert "dest_folder=" in second["detail"] and "compute_parallel" in second["detail"]
        assert _files(project) == before  # refused before any change

        finished = _result(first, "finish\n")

    assert finished["success"] is True, finished
    assert project.read_bytes() == PROJECT_BYTES and _residue(project) == []
    # The same call succeeds once the first run is over.
    second = _result(_start(project, executable, "02"))
    assert second["success"] is True, second
    assert _plans(second["launches"][0][1].encode("latin-1")) == ["p02"]
    assert project.read_bytes() == PROJECT_BYTES and _residue(project) == []


def test_copy_made_during_a_run_has_the_full_project(project, executable, tmp_path):
    copy = tmp_path / "copy"
    with _running(project, executable):
        second = _result(_start(project, executable, "02", dest=copy))
        assert second["success"] is True, second
        assert [Path(folder) for folder, _ in second["launches"]] == [copy]
        assert (copy / "Demo.prj").read_bytes() == PROJECT_BYTES
        assert _residue(copy / "Demo.prj") == []
        assert _plans(project.read_bytes()) == ["p01"]  # the first run is untouched
    assert project.read_bytes() == PROJECT_BYTES


def test_project_edits_are_refused_during_a_run(project, executable):
    with _running(project, executable):
        ras = _init(project, executable)
        before = _files(project)
        for edit in (
            lambda: RasPlan.clone_plan("02", ras_object=ras),
            lambda: RasPlan.clone_unsteady("01", ras_object=ras),
            lambda: RasPlan.delete_plan("02", ras_object=ras),
            lambda: RasPlan.renumber_plan("02", "05", ras_object=ras),
            lambda: ras.set_current_plan("02"),
        ):
            with pytest.raises(single_plan.SinglePlanProjectError, match="for plan 01"):
                edit()
        assert _files(project) == before
    assert project.read_bytes() == PROJECT_BYTES


@pytest.mark.parametrize("next_use", ["compute", "edit"])
def test_project_left_reduced_by_a_crash_is_recovered(project, executable, next_use):
    with _running(project, executable) as first:
        first.communicate("crash\n", timeout=120)
    assert _plans(project.read_bytes()) == ["p01"] and _residue(project)

    ras = _init(project, executable)
    assert list(ras.plan_df["plan_number"]) == ["01", "02"]
    assert _plans(project.read_bytes()) == ["p01"]  # reading changes nothing

    if next_use == "compute":
        second = _result(_start(project, executable, "02"))
        assert second["success"] is True, second
        assert project.read_bytes() == PROJECT_BYTES
    else:
        assert RasPlan.clone_plan("02", ras_object=ras) == "03"
        assert _plans(project.read_bytes()) == ["p01", "p02", "p03"]
    assert _residue(project) == []


_READER = """
import sys, time
from ras_commander._single_plan_project import read_declared_project
expected = open(sys.argv[2], "rb").read()
print("ready", flush=True)
count, end = 0, time.monotonic() + 4
while time.monotonic() < end:
    if read_declared_project(sys.argv[1]) != expected:
        sys.exit("a reduced project was reported")
    count += 1
print(count)
"""


def test_readers_never_see_or_disturb_a_reduced_project(project, tmp_path, monkeypatch):
    monkeypatch.setattr(single_plan, "_engine_process_records", lambda: [])
    expected = tmp_path / "expected.prj"
    expected.write_bytes(PROJECT_BYTES)
    environment = dict(os.environ, PYTHONPATH=str(Path(single_plan.__file__).parents[1]))
    readers = [
        _POPEN([sys.executable, "-c", _READER, str(project), str(expected)],
               stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=environment)
        for _ in range(2)
    ]
    try:
        for reader in readers:
            assert reader.stdout.readline().strip() == "ready"
        end, cycles = time.monotonic() + 3, 0
        while time.monotonic() < end:
            transaction = single_plan.SinglePlanProjectTransaction(project, "02")
            transaction.apply()
            outcome = transaction.restore()
            assert outcome.ok, outcome.detail
            cycles += 1
        for reader in readers:
            output, errors = reader.communicate(timeout=60)
            assert reader.returncode == 0, errors
            assert int(output) > 0
    finally:
        for reader in readers:
            reader.kill()
            reader.communicate()
    assert cycles > 0
    assert project.read_bytes() == PROJECT_BYTES and _residue(project) == []


# ------------------------------------------------- states no launch cleans up


def _leave_claim(prj, *, alive, backup=PROJECT_BYTES, current=None):
    """The files of a launch of plan 01, owned by this or by a dead process."""
    import psutil

    reduced, _ = single_plan.filter_project_declaration(PROJECT_BYTES, "01")
    owner = {"pid": os.getpid(), "host": socket.gethostname(),
             "create_time": psutil.Process().create_time() if alive else 1.0}
    prj.with_name(prj.name + single_plan.CLAIM_SUFFIX).write_text(json.dumps({
        "format": single_plan.CLAIM_FORMAT, "owner": owner, "launch_owner": "test",
        "plan_number": "01", "original_sha256": single_plan._sha256(PROJECT_BYTES),
        "filtered_sha256": single_plan._sha256(reduced)}), encoding="utf-8")
    if backup is not None:
        prj.with_name(prj.name + single_plan.BACKUP_SUFFIX).write_bytes(backup)
    prj.write_bytes(reduced if current is None else current)


@pytest.mark.parametrize("backup", [None, b"damaged"])
def test_reduced_project_without_a_proved_backup_is_an_error(project, monkeypatch, backup):
    monkeypatch.setattr(single_plan, "_SETTLE_SECONDS", 0.1)
    _leave_claim(project, alive=False, backup=backup)
    with pytest.raises(single_plan.SinglePlanProjectError, match="full plan list of Demo.prj"):
        single_plan.read_declared_project(project)


def test_project_repaired_after_a_crash_is_read_as_it_is(project):
    repaired = PROJECT_BYTES + b"Plan File=p07\r\n"
    _leave_claim(project, alive=False, current=repaired)
    assert single_plan.read_declared_project(project) == repaired


def test_rewrite_by_a_running_engine_does_not_hide_plans(project):
    _leave_claim(project, alive=True, current=b"Proj Title=rewritten\r\nPlan File=p01\r\n")
    assert single_plan.read_declared_project(project) == PROJECT_BYTES


def test_unwritten_claim_does_not_block_reading(project, monkeypatch):
    monkeypatch.setattr(single_plan, "_SETTLE_SECONDS", 0.1)
    project.with_name(project.name + single_plan.CLAIM_SUFFIX).write_bytes(b"")
    assert single_plan.read_declared_project(project) == PROJECT_BYTES


def test_geometry_preprocessor_refuses_before_changing_the_plan(project, executable):
    _leave_claim(project, alive=True)
    ras = _init(project, executable)
    before = _files(project)
    result = GeomPreprocessor.run_geometry_preprocessor(
        "02", ras_object=ras, dialog_watchdog=False)
    assert result.success is False
    assert "for plan 01" in result.error
    after = {n: d for n, d in _files(project).items() if not n.endswith(".lock")}
    assert after == before


@pytest.mark.parametrize("engine", ["native", "rust"])
def test_compute_plan_refuses_with_each_preprocess_engine(
    project, executable, monkeypatch, engine
):
    monkeypatch.setattr(RasTcu, "status", staticmethod(
        lambda **kwargs: TcuStatus(True, "test", None, None, "simulated")))
    _leave_claim(project, alive=True)
    ras = _init(project, executable)
    before = _files(project)
    result = RasCmdr.compute_plan(
        "02", ras_object=ras, preprocess_engine=engine, dialog_watchdog=False)
    assert result.success is False
    assert "for plan 01" in result.execution_details["failure_detail"]
    assert _files(project) == before
