"""2D flow option sections: duplicated keys, unmodeled keys and section ends.

Real data: BaldEagleCrkMulti2D p06, whose default 2D section holds
``UNET D2 Cores`` twice and whose sections carry nine ``UNET D2`` keys the
option table does not model. Constructed plans cover disagreeing copies and
records after a ``UNET D1D2``/``PS`` record.
"""

import logging
import shutil
from pathlib import Path

import pytest

from ras_commander import RasExamples
from ras_commander.RasPlan import RasPlan


class _DummyRas:
    def check_initialized(self):
        return None


UNMODELED = [
    "UNET D2 Turbulence Formulation",
    "UNET D2 Minimum Iterations",
    "UNET D2 Maximum Iterations",
    "UNET D2 Restart Number",
    "UNET D2 Relaxation Coeff",
    "UNET D2 SOR Precondition Iterations",
    "UNET D2 ILUT Maximum Fill",
    "UNET D2 ILUT Tolerance",
    "UNET D2 Convergence Tolerance",
]


@pytest.fixture(scope="module")
def bald_eagle_project(tmp_path_factory):
    return Path(RasExamples.extract_project(
        "BaldEagleCrkMulti2D", output_path=tmp_path_factory.mktemp("ras_examples")
    ))


@pytest.fixture
def p06(bald_eagle_project, tmp_path):
    target = tmp_path / "BaldEagleDamBrk.p06"
    shutil.copy2(bald_eagle_project / target.name, target)
    return target


def _key(line: bytes) -> str:
    return line.split(b"=", 1)[0].decode("ascii")


def _value(line: bytes) -> str:
    return line.split(b"=", 1)[1].decode("ascii").strip()


def _layout(path: Path):
    """Return (lines, first name index, D1D2 index) of a plan file."""
    lines = path.read_bytes().splitlines()
    name_at = next(i for i, line in enumerate(lines) if line.startswith(b"UNET D2 Name="))
    end_at = next(i for i, line in enumerate(lines) if line.startswith(b"UNET D1D2 "))
    return lines, name_at, end_at


def _cores(lines, start, end):
    return [i for i in range(start, end) if _key(lines[i]) == "UNET D2 Cores"]


def test_p06_reader_logs_unmodeled_keys_and_keeps_shape(p06, caplog):
    lines, name_at, end_at = _layout(p06)
    assert len(_cores(lines, 0, name_at)) == 2  # default section: two copies, both 0
    assert len(_cores(lines, name_at, end_at)) == 1

    with caplog.at_level(logging.INFO, logger="ras_commander.RasPlan"):
        options = RasPlan.get_2d_flow_options(p06, ras_object=_DummyRas())

    assert set(options) == {"source", "plan_path", "program_version", "plan", "default", "areas"}
    assert options["default"]["cores"] == 0
    assert [area["name"] for area in options["areas"]] == ["BaldEagleCr"]
    assert options["areas"][0]["cores"] == 12
    assert set(options["default"]) == {
        api for api, meta in RasPlan.TWO_D_FLOW_AREA_OPTION_KEYS.items()
    }
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]

    (message,) = [r.getMessage() for r in caplog.records if "does not model" in r.getMessage()]
    assert "does not model 18 UNET D2 record(s)" in message
    for section, start, end in (("default", 0, name_at), ("'BaldEagleCr'", name_at, end_at)):
        for key in UNMODELED:
            (index,) = [i for i in range(start, end) if _key(lines[i]) == key]
            assert f"{section} line {index + 1}: {key}" in message


def test_p06_set_writes_every_copy_in_targeted_sections(p06, caplog):
    before, name_at, end_at = _layout(p06)
    default_cores = _cores(before, 0, name_at)
    area_cores = _cores(before, name_at, end_at)

    with caplog.at_level(logging.INFO, logger="ras_commander.RasPlan"):
        assert RasPlan.set_2d_flow_options(
            p06, cores=4, include_default=True, ras_object=_DummyRas()
        )
    after = p06.read_bytes().splitlines()
    assert len(after) == len(before)
    for index in default_cores + area_cores:
        assert _key(after[index]) == "UNET D2 Cores" and _value(after[index]) == "4"
    unchanged = set(range(len(before))) - set(default_cores) - set(area_cores)
    assert all(after[i] == before[i] for i in unchanged)
    assert any(
        f"all 2 copies in the default 2D section (lines {default_cores[0] + 1}, "
        f"{default_cores[1] + 1})" in r.getMessage() for r in caplog.records
    )

    options = RasPlan.get_2d_flow_options(p06, ras_object=_DummyRas())
    assert options["default"]["cores"] == 4
    assert options["areas"][0]["cores"] == 4

    # Targeting the named area leaves both default copies alone.
    RasPlan.set_2d_flow_options(p06, mesh_name="BaldEagleCr", cores=6, ras_object=_DummyRas())
    final = p06.read_bytes().splitlines()
    assert [_value(final[i]) for i in default_cores] == ["4", "4"]
    assert [_value(final[i]) for i in area_cores] == ["6"]


def _plan(path: Path, *records: str) -> Path:
    path.write_text(
        "\n".join([
            "Plan Title=2D Sections",
            "Program Version=6.60",
            "Geom File=g01",
            "Flow File=u01",
            "Computation Interval=10SEC",
            "UNET D2 Cores= 2 ",
            "UNET D2 Theta= 1 ",
            "UNET D2 Cores= 8 ",
            *records,
            "DSS File=dss",
        ]) + "\n",
        encoding="utf-8",
    )
    return path


def test_disagreeing_copies_are_reported_without_choosing_for_hec_ras(tmp_path, caplog):
    plan = _plan(tmp_path / "Project.p01", "UNET D2 Name=Area A", "UNET D2 Theta= 1 ")

    with caplog.at_level(logging.INFO, logger="ras_commander.RasPlan"):
        options = RasPlan.get_2d_flow_options(plan, ras_object=_DummyRas())

    assert options["default"]["cores"] == 8
    (warning,) = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert "default 2D section holds UNET D2 Cores 2 times" in warning
    assert "line 6: 2, line 8: 8" in warning
    assert "not been tested" in warning

    RasPlan.set_2d_flow_options(plan, cores=3, include_default=True, ras_object=_DummyRas())
    lines = plan.read_text(encoding="utf-8").splitlines()
    assert [line for line in lines if line.startswith("UNET D2 Cores")] == [
        "UNET D2 Cores= 3 ", "UNET D2 Cores= 3 ", "UNET D2 Cores= 3 ",
    ]
    # The named area had no Cores record: one was inserted inside its section.
    name_at = lines.index("UNET D2 Name=Area A")
    assert lines[name_at:name_at + 4] == [
        "UNET D2 Name=Area A", "UNET D2 Theta= 1 ", "UNET D2 Cores= 3 ", "DSS File=dss",
    ]


@pytest.mark.parametrize("closer", ["UNET D1D2 MaxIter= 0 ", "PS Theta=1"])
def test_named_section_ends_at_d1d2_or_ps_record(tmp_path, caplog, closer):
    plan = _plan(
        tmp_path / "Project.p01",
        "UNET D2 Name=Area A",
        "UNET D2 Theta= 1 ",
        "UNET D2 Cores= 4 ",
        closer,
        "UNET D2 Cores= 9 ",
    )

    with caplog.at_level(logging.INFO, logger="ras_commander.RasPlan"):
        options = RasPlan.get_2d_flow_options(plan, ras_object=_DummyRas())

    assert options["areas"] == [{"name": "Area A", "theta": 1.0, "cores": 4}]
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any("belong to no section" in w and "line 13: UNET D2 Cores" in w for w in warnings)

    RasPlan.set_2d_flow_options(
        plan, mesh_name="Area A", cores=5, solver_type="PARDISO", ras_object=_DummyRas()
    )
    lines = plan.read_text(encoding="utf-8").splitlines()
    closer_at = lines.index(closer)
    assert lines[closer_at - 2:closer_at] == ["UNET D2 Cores= 5 ", "UNET D2 SolverType= PARDISO "]
    assert lines[closer_at + 1] == "UNET D2 Cores= 9 "
