"""Non-Newtonian block read/write in unsteady flow files."""

import logging
import re
import shutil
from pathlib import Path

import pytest

from ras_commander import RasUnsteady

ROOT = Path(__file__).parents[1]
# Saved by the HEC-RAS GUI: selectors carry a trailing comma ("Key= 0 ,"), and
# other blocks follow the Non-Newtonian one.
GUI_FILE = ROOT / "research/fixtures/met_data/precip_01_enabled_none_gui_davis.u01"
# Earlier 6.x layout: "Voellmy Phi", no "Voellmy X"; the block ends the file.
EARLY_FILE = ROOT / "tests/fixtures/rasunsteady_fixed_width/BaldEagleDamBrk.u02"

NN_LINE = re.compile(
    r"^(Non-Newtonian |User Yeild|User Viscosity|Herschel-Bulkley|Clastic Method"
    r"|Coulomb Phi|Voellmy )[^\n]*\n",
    re.MULTILINE,
)


def _read(path):
    return path.read_bytes().decode("utf-8", errors="replace").replace("\r\n", "\n")


@pytest.fixture
def gui_file(tmp_path):
    return Path(shutil.copy2(GUI_FILE, tmp_path / "gui.u01"))


@pytest.fixture
def blockless_file(tmp_path):
    path = tmp_path / "plain.u01"
    path.write_text(NN_LINE.sub("", _read(EARLY_FILE)), encoding="utf-8")
    assert "Non-Newtonian" not in path.read_text(encoding="utf-8")
    return path


def _set_bingham(path):
    RasUnsteady.set_non_newtonian_method(path, "Bingham")
    RasUnsteady.set_non_newtonian_concentration(
        path, cv=50.0, bulking_method="Bulk Fluid Volume", max_cv=60.0
    )
    RasUnsteady.set_non_newtonian_shear(
        path, yield_method="User Yield", user_yield=700.0,
        visc_method="User Defined Viscosity", user_viscosity=100.0,
    )
    RasUnsteady.set_non_newtonian_herschel_bulkley(path, k=2.0)
    RasUnsteady.set_non_newtonian_clastic(
        path, clastic_method="Voellmy", coulomb_phi=12.0, voellmy_x=500.0,
        hindered_fv=1, high_c_transport=2,
    )


def _assert_bingham(path):
    assert RasUnsteady.get_non_newtonian_method(path)["method_id"] == 1
    concentration = RasUnsteady.get_non_newtonian_concentration(path)
    assert concentration["cv"] == 50.0
    assert concentration["max_cv"] == 60.0
    assert concentration["bulking_method"] == 1
    shear = RasUnsteady.get_non_newtonian_shear(path)
    assert (shear["yield_method"], shear["user_yield"]) == (1, 700.0)
    assert (shear["visc_method"], shear["user_viscosity"]) == (2, 100.0)
    assert RasUnsteady.get_non_newtonian_herschel_bulkley(path) == {"k": 2.0, "n": 0.0}
    clastic = RasUnsteady.get_non_newtonian_clastic(path)
    assert (clastic["clastic_method"], clastic["coulomb_phi"]) == (1, 12.0)
    assert (clastic["voellmy_x"], clastic["hindered_fv"]) == (500.0, 1)
    assert clastic["high_c_transport"] == 2


def test_setters_round_trip_through_gui_layout(gui_file):
    before = _read(gui_file).splitlines()
    _set_bingham(gui_file)
    _assert_bingham(gui_file)

    after = _read(gui_file).splitlines()
    assert [line.split("=")[0] for line in after] == [line.split("=")[0] for line in before]
    assert "Non-Newtonian Bulking Method= 1 ," in after
    assert NN_LINE.sub("", "\n".join(after) + "\n") == NN_LINE.sub("", "\n".join(before) + "\n")


def test_setters_create_a_missing_block(blockless_file):
    before = _read(blockless_file)
    _set_bingham(blockless_file)
    _assert_bingham(blockless_file)

    after = _read(blockless_file)
    assert after.startswith(before)
    gui_keys = [m.group(0).split("=")[0] for m in NN_LINE.finditer(_read(GUI_FILE))]
    new_keys = [m.group(0).split("=")[0] for m in NN_LINE.finditer(after)]
    assert new_keys == gui_keys


@pytest.mark.parametrize("setter, kwargs", [
    (RasUnsteady.set_non_newtonian_method, {"method": 1}),
    (RasUnsteady.set_non_newtonian_concentration, {"cv": 50.0}),
    (RasUnsteady.set_non_newtonian_shear, {"user_yield": 700.0}),
    (RasUnsteady.set_non_newtonian_herschel_bulkley, {"k": 2.0}),
    (RasUnsteady.set_non_newtonian_clastic, {"ds": 0.5}),
])
def test_every_setter_writes_to_a_file_without_the_block(blockless_file, setter, kwargs):
    before = _read(blockless_file)
    setter(blockless_file, **kwargs)
    assert len(NN_LINE.findall(_read(blockless_file))) == 19
    assert _read(blockless_file).startswith(before)


def test_missing_line_is_inserted_in_block_order(tmp_path):
    path = Path(shutil.copy2(EARLY_FILE, tmp_path / "early.u02"))
    RasUnsteady.set_non_newtonian_clastic(path, voellmy_x=500.0)
    lines = _read(path).splitlines()
    at = lines.index("Voellmy X=500.0")
    assert lines[at - 1] == "Voellmy Phi=0"
    assert lines[at + 1].startswith("Non-Newtonian Hindered FV=")


@pytest.mark.parametrize("name", ["cv", "max_cv"])
@pytest.mark.parametrize("value", [-1.0, 100.0, float("nan")])
def test_impossible_concentration_is_rejected_before_writing(gui_file, name, value):
    before = gui_file.read_bytes()
    with pytest.raises(ValueError, match="percent"):
        RasUnsteady.set_non_newtonian_concentration(gui_file, **{name: value})
    assert gui_file.read_bytes() == before


@pytest.fixture
def warnings_seen():
    records = []

    class Collector(logging.Handler):
        def emit(self, record):
            records.append(record.getMessage())

    logger = logging.getLogger("ras_commander.RasUnsteady")
    handler = Collector(level=logging.WARNING)
    logger.addHandler(handler)
    yield records
    logger.removeHandler(handler)


def test_fraction_is_flagged_with_both_bulking_factors(gui_file, warnings_seen):
    RasUnsteady.set_non_newtonian_concentration(gui_file, cv=0.70)
    assert len(warnings_seen) == 1
    assert "1.007" in warnings_seen[0] and "3.33" in warnings_seen[0]


def test_percent_is_not_flagged(gui_file, warnings_seen):
    RasUnsteady.set_non_newtonian_concentration(gui_file, cv=70.0, max_cv=75.0)
    RasUnsteady.set_non_newtonian_concentration(gui_file, cv=0)
    assert warnings_seen == []
