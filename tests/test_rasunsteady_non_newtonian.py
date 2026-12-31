"""File-format regressions for the Non-Newtonian unsteady-flow API."""

import warnings
from pathlib import Path

import pytest

from ras_commander import RasUnsteady


_GUI_FLOW = (
    Path(__file__).parent / "fixtures" / "precipitation" / "gdal_netcdf_davis"
    / "DavisStormSystem.gui_imported.u01"
)
_GREENFIELD = (
    b"Flow Title=Test flow\r\n"
    b"Program Version=7.00\r\n"
    b"BEGIN FILE DESCRIPTION:\r\n"
    b"END FILE DESCRIPTION:\r\n"
    b"Use Restart=0"
)


@pytest.fixture
def existing_flow(tmp_path):
    flow = tmp_path / "existing.u01"
    flow.write_bytes(_GUI_FLOW.read_bytes())
    return flow


@pytest.mark.parametrize("parameter", ["cv", "max_cv"])
@pytest.mark.parametrize("value", [-0.1, float("nan"), float("inf"), float("-inf"), 100.01])
def test_concentration_rejects_invalid_percent(existing_flow, parameter, value):
    original = existing_flow.read_bytes()
    updates = {"cv": 70.0, "max_cv": 75.0, "bulking_method": 1, parameter: value}
    with pytest.raises(ValueError, match=rf"{parameter}.*percent"):
        RasUnsteady.set_non_newtonian_concentration(existing_flow, **updates)
    assert existing_flow.read_bytes() == original


@pytest.mark.parametrize("parameter", ["cv", "max_cv"])
@pytest.mark.parametrize("value", [0.70, 1.0])
def test_concentration_warns_about_fraction(existing_flow, caplog, parameter, value):
    with pytest.warns(UserWarning, match=rf"{parameter}.*percent.*fraction") as caught:
        RasUnsteady.set_non_newtonian_concentration(existing_flow, **{parameter: value})
    assert len(caught) == 1
    assert Path(caught[0].filename) == Path(__file__)
    assert caplog.messages.count(str(caught[0].message)) == 1
    assert RasUnsteady.get_non_newtonian_concentration(existing_flow)[parameter] == value


@pytest.mark.parametrize(("cv", "max_cv"), [(70.0, 75.0), (0.0, 100.0), (100.0, 100.0)])
def test_concentration_accepts_percent_without_warning(existing_flow, caplog, cv, max_cv):
    with warnings.catch_warnings():
        warnings.simplefilter("error", UserWarning)
        RasUnsteady.set_non_newtonian_concentration(existing_flow, cv=cv, max_cv=max_cv)
    assert not [record for record in caplog.records if record.levelname == "WARNING"]
    concentration = RasUnsteady.get_non_newtonian_concentration(existing_flow)
    assert concentration["cv"] == cv
    assert concentration["max_cv"] == max_cv


@pytest.mark.parametrize(
    ("method", "method_id", "method_name"),
    [
        (" bingham ", 1, "Bingham"),
        (2, 2, "O'Brien (Quadratic)"),
        ("4", 4, "Generalized Herschel-Bulkley"),
    ],
)
def test_initialize_and_configure_non_newtonian_flow(tmp_path, method, method_id, method_name):
    flow = tmp_path / "greenfield.u01"
    flow.write_bytes(_GREENFIELD)

    RasUnsteady.set_non_newtonian_method(str(flow), method, create_if_missing=True)

    # Record order, separators and spelling match the HEC-RAS 7.0 GUI-written Non-Newtonian block
    # (without unrelated Lava Activation / Viscosity records).
    expected_block = (
        f"Non-Newtonian Method= {method_id} ,\r\n"
        "Non-Newtonian Constant Vol Conc=0\r\n"
        "Non-Newtonian Yield Method= 0 ,\r\n"
        "Non-Newtonian Yield Coef=0, 0\r\n"
        "User Yeild=   0\r\n"
        "Non-Newtonian Sed Visc= 0 ,\r\n"
        "Non-Newtonian Obrian B=0\r\n"
        "User Viscosity=0\r\n"
        "User Viscosity Ratio=0\r\n"
        "Herschel-Bulkley Coef=0, 0\r\n"
        "Clastic Method= 0 ,\r\n"
        "Coulomb Phi=0\r\n"
        "Voellmy X=0\r\n"
        "Non-Newtonian Hindered FV= 0\r\n"
        "Non-Newtonian FV K=0\r\n"
        "Non-Newtonian ds=0\r\n"
        "Non-Newtonian Max Cv=0\r\n"
        "Non-Newtonian Bulking Method= 0 ,\r\n"
        "Non-Newtonian High C Transport= 0 ,\r\n"
    ).encode("ascii")
    assert flow.read_bytes() == _GREENFIELD + b"\r\n" + expected_block
    assert RasUnsteady.get_non_newtonian_method(flow) == {
        "method_id": method_id, "method_name": method_name,
    }
    assert RasUnsteady.get_non_newtonian_concentration(flow)["cv"] == 0.0
    assert RasUnsteady.get_non_newtonian_shear(flow)["user_yield"] == 0.0
    assert RasUnsteady.get_non_newtonian_herschel_bulkley(flow) == {"k": 0.0, "n": 0.0}
    assert RasUnsteady.get_non_newtonian_clastic(flow)["voellmy_x"] == 0.0

    RasUnsteady.set_non_newtonian_concentration(flow, cv=70.0, max_cv=75.0, bulking_method=1)
    assert RasUnsteady.get_non_newtonian_concentration(flow) == {
        "cv": 70.0, "max_cv": 75.0, "bulking_method": 1,
        "bulking_method_name": "Bulk Fluid Volume",
    }

    RasUnsteady.set_non_newtonian_shear(
        flow, yield_method=1, user_yield=700.0, visc_method=2, user_viscosity=100.0,
        obrien_b=12.0,
    )
    shear = RasUnsteady.get_non_newtonian_shear(flow)
    assert (shear["yield_method"], shear["user_yield"]) == (1, 700.0)
    assert (shear["visc_method"], shear["user_viscosity"], shear["obrien_b"]) == (2, 100.0, 12.0)

    if method_id == 4:
        RasUnsteady.set_non_newtonian_herschel_bulkley(flow, k=10.0, n=0.8)
        assert RasUnsteady.get_non_newtonian_herschel_bulkley(flow) == {"k": 10.0, "n": 0.8}

    configured = flow.read_bytes()
    RasUnsteady.set_non_newtonian_method(flow, method, create_if_missing=True)
    assert flow.read_bytes() == configured


def test_initialize_preserves_existing_block(existing_flow):
    original = existing_flow.read_bytes()
    RasUnsteady.set_non_newtonian_method(existing_flow, 0, create_if_missing=True)
    assert existing_flow.read_bytes() == original

    RasUnsteady.set_non_newtonian_method(existing_flow, 3, create_if_missing=True)
    original = original.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
    assert existing_flow.read_bytes() == original.replace(
        b"Non-Newtonian Method= 0 ,", b"Non-Newtonian Method= 3 ,",
    )


def test_clastic_setter_edits_initialized_block(tmp_path):
    flow = tmp_path / "greenfield.u01"
    flow.write_bytes(_GREENFIELD + b"\r\n")

    RasUnsteady.set_non_newtonian_method(flow, "Clastic Grain-Flow", create_if_missing=True)
    RasUnsteady.set_non_newtonian_clastic(flow, clastic_method=1, voellmy_x=750.0)
    clastic = RasUnsteady.get_non_newtonian_clastic(flow)
    assert (clastic["clastic_method"], clastic["voellmy_x"]) == (1, 750.0)


def test_read_native_comma_delimited_method_codes(existing_flow):
    original = existing_flow.read_bytes()
    for key in (
        b"Non-Newtonian Bulking Method",
        b"Non-Newtonian Yield Method",
        b"Non-Newtonian Sed Visc",
        b"Clastic Method",
        b"Non-Newtonian High C Transport",
    ):
        old = key + b"= 0 ,"
        assert old in original
        original = original.replace(old, key + b"= 1 ,")
    existing_flow.write_bytes(original)

    assert RasUnsteady.get_non_newtonian_concentration(existing_flow)["bulking_method"] == 1
    shear = RasUnsteady.get_non_newtonian_shear(existing_flow)
    assert (shear["yield_method"], shear["visc_method"]) == (1, 1)
    clastic = RasUnsteady.get_non_newtonian_clastic(existing_flow)
    assert (clastic["clastic_method"], clastic["high_c_transport"]) == (1, 1)


def test_missing_block_requires_opt_in_and_valid_method(tmp_path, caplog):
    flow = tmp_path / "greenfield.u01"
    flow.write_bytes(_GREENFIELD)
    RasUnsteady.set_non_newtonian_method(flow, "Bingham")
    assert flow.read_bytes() == _GREENFIELD
    assert any("Non-Newtonian Method=" in message for message in caplog.messages)

    with pytest.raises(ValueError, match="Unknown Non-Newtonian method"):
        RasUnsteady.set_non_newtonian_method(flow, "invalid", create_if_missing=True)
    assert flow.read_bytes() == _GREENFIELD


@pytest.mark.parametrize("bad_value", [True, False, "30", "0.7"])
@pytest.mark.parametrize("param", ["cv", "max_cv"])
def test_non_real_and_bool_concentrations_rejected(existing_flow, param, bad_value):
    before = existing_flow.read_bytes()
    with pytest.raises(ValueError, match=f"{param} must be a finite percent from 0 to 100"):
        RasUnsteady.set_non_newtonian_concentration(existing_flow, **{param: bad_value})
    assert existing_flow.read_bytes() == before


def test_initialized_block_matches_gui_fixture_slice_and_rejects_bool_method(tmp_path):
    fixture = Path(__file__).resolve().parents[1] / "research/fixtures/met_data/precip_02_constant_gui_davis.u01"
    fixture_lines = fixture.read_bytes().replace(b"\r\n", b"\n").splitlines()
    start = fixture_lines.index(b"Non-Newtonian Method= 0 ,")
    end = fixture_lines.index(b"Non-Newtonian High C Transport= 0 ,")
    expected_gui_block = b"\r\n".join(fixture_lines[start : end + 1]) + b"\r\n"

    flow = tmp_path / "greenfield.u01"
    flow.write_bytes(_GREENFIELD)
    RasUnsteady.set_non_newtonian_method(flow, 0, create_if_missing=True)
    assert flow.read_bytes() == _GREENFIELD + b"\r\n" + expected_gui_block

    with pytest.raises(ValueError, match="method must be int or str"):
        RasUnsteady.set_non_newtonian_method(flow, True)


@pytest.mark.parametrize(("setter", "kwargs"), [
    (RasUnsteady.set_non_newtonian_concentration, {"cv": 70.0}),
    (RasUnsteady.set_non_newtonian_shear, {"user_yield": 700.0}),
    (RasUnsteady.set_non_newtonian_herschel_bulkley, {"k": 2.0}),
    (RasUnsteady.set_non_newtonian_clastic, {"ds": 0.5}),
])
def test_parameter_setters_warn_when_the_block_is_missing(tmp_path, caplog, setter, kwargs):
    caplog.set_level("INFO")
    flow = tmp_path / "greenfield.u01"
    flow.write_bytes(_GREENFIELD)

    setter(flow, **kwargs)

    assert flow.read_bytes() == _GREENFIELD
    assert any("create_if_missing=True" in message for message in caplog.messages)
    assert not any(message.startswith("Set ") for message in caplog.messages)
