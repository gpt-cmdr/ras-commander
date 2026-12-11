"""Literal (short-form) HDF output names on the HEC-RAS BaldEagleDamBrk.p06 plan.

The example plan stores four of its nine ``HDF Additional Output Variable``
names in a short form. ``literal=True`` writes names exactly as given; the
default path still rewrites short forms as full labels.
"""

import logging
import shutil
from pathlib import Path

import pytest

from ras_commander import RasExamples
from ras_commander.RasPlan import RasPlan

KEY = "HDF Additional Output Variable="

P06_NAMES = [
    "Cell Invert Depth",
    "Cell Velocity",
    "Cell Flow Balance",
    "Face Eddy Viscosity",
    "Face Flow",
    "Face Water Surface",
    "Face Tangential Velocity",
    "Face Shear Stress",
    "Face Point (Node) Velocities",
]

SHORT_TO_FULL = {
    "Cell Invert Depth": "Cell Invert Depth (WSE - Cell Min Elev)",
    "Cell Flow Balance": "Cell Flow Balance (inflows - outflows)",
    "Face Tangential Velocity": "Face Tangential Velocity (Both sides of each face)",
    "Face Point (Node) Velocities": "Face Point (Node) Velocities*",
}


class _DummyRas:
    def check_initialized(self):
        return None


@pytest.fixture(scope="module")
def p06_source(tmp_path_factory):
    try:
        project = Path(
            RasExamples.extract_project(
                "BaldEagleCrkMulti2D", output_path=tmp_path_factory.mktemp("be")
            )
        )
    except Exception as exc:
        pytest.skip(f"Official example archive unavailable: {exc}")
    return project / "BaldEagleDamBrk.p06"


@pytest.fixture
def p06(p06_source, tmp_path):
    plan = tmp_path / p06_source.name
    shutil.copyfile(p06_source, plan)
    return plan


def _output_lines(data: bytes):
    lines = data.splitlines(keepends=True)
    return [(i, line) for i, line in enumerate(lines) if line.startswith(KEY.encode())]


def test_table_holds_exactly_the_short_forms_in_p06(p06):
    names = RasPlan.get_hdf_output_variables(p06, ras_object=_DummyRas())
    assert names == P06_NAMES
    catalogue = set(RasPlan.list_available_hdf_output_variables())
    short = [name for name in names if name not in catalogue]
    assert dict.fromkeys(short) == dict.fromkeys(SHORT_TO_FULL)
    assert RasPlan.HDF_OUTPUT_VARIABLE_SHORT_FORMS == SHORT_TO_FULL
    assert set(SHORT_TO_FULL.values()) <= catalogue


def test_literal_round_trip_leaves_p06_byte_identical(p06):
    before = p06.read_bytes()
    names = RasPlan.get_hdf_output_variables(p06, ras_object=_DummyRas())
    assert RasPlan.set_hdf_output_variables(
        p06, names, literal=True, ras_object=_DummyRas()
    )
    assert p06.read_bytes() == before


def test_literal_swaps_short_and_full_forms_in_place(p06):
    before = p06.read_bytes()
    full = [SHORT_TO_FULL.get(name, name) for name in P06_NAMES]

    assert RasPlan.set_hdf_output_variables(p06, full, literal=True, ras_object=_DummyRas())
    after_full = p06.read_bytes()
    old_lines, new_lines = _output_lines(before), _output_lines(after_full)
    assert [i for i, _ in new_lines] == [i for i, _ in old_lines]
    assert [line.decode().split("=", 1)[1].strip() for _, line in new_lines] == full
    # Only the four short-form lines changed; line endings are kept.
    changed = [i for (i, a), (_, b) in zip(old_lines, new_lines) if a != b]
    assert len(changed) == 4
    assert after_full.count(b"\r\n") == before.count(b"\r\n")

    assert RasPlan.set_hdf_output_variables(
        p06, P06_NAMES, literal=True, ras_object=_DummyRas()
    )
    assert p06.read_bytes() == before


def test_default_still_normalizes_short_forms(p06, caplog):
    before_lines = _output_lines(p06.read_bytes())
    with caplog.at_level(logging.WARNING, logger="ras_commander.RasPlan"):
        assert RasPlan.set_hdf_output_variables(
            p06, ["Cell Invert Depth"], ras_object=_DummyRas()
        )
    assert any(
        "Normalizing HDF output variable 'Cell Invert Depth'" in record.getMessage()
        for record in caplog.records
    )
    after_lines = _output_lines(p06.read_bytes())
    assert [i for i, _ in after_lines] == [i for i, _ in before_lines]
    assert after_lines[0][1].decode().rstrip("\r\n") == (
        KEY + "Cell Invert Depth (WSE - Cell Min Elev)"
    )


def test_default_still_refuses_short_node_velocity_name(p06):
    before = p06.read_bytes()
    with pytest.raises(ValueError, match="Unknown HDF output variable"):
        RasPlan.set_hdf_output_variables(
            p06, ["Face Point (Node) Velocities"], ras_object=_DummyRas()
        )
    assert p06.read_bytes() == before


@pytest.mark.parametrize(
    "name",
    [
        "Cell Invert Dep",  # truncated
        "cell invert depth",  # case differs
        "Cell Cumulative Precipitation",  # default alias, not found in any example plan
        "Not A Variable",
    ],
)
def test_literal_refuses_unknown_names_without_writing(p06, name):
    before = p06.read_bytes()
    with pytest.raises(ValueError, match="refusing to write it literally"):
        RasPlan.set_hdf_output_variables(
            p06, ["Face Flow", name], literal=True, ras_object=_DummyRas()
        )
    with pytest.raises(ValueError, match="refusing to write it literally"):
        RasPlan.add_hdf_output_variable(p06, name, literal=True, ras_object=_DummyRas())
    assert p06.read_bytes() == before
