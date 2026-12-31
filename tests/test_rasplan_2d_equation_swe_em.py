"""SWE-EM support for the 2D equation-set plan option.

HEC-RAS 6.6 and 7.0.2 write ``UNET D2 Equation= 2`` for the SWE-EM solver
(0 = diffusion wave, 1 = SWE-ELM, 2 = SWE-EM). Verified by computing a 2D
example plan with each code through ``RasCmdr`` and reading the plan HDF
``2D Equation Set`` attribute back (see the pull request for the evidence).
These tests are offline and exercise only the plan-text and HDF-attribute
readers.
"""

from decimal import Decimal

import h5py
import numpy as np
import pytest

from ras_commander.RasPlan import RasPlan
from ras_commander.hdf.HdfPlan import HdfPlan


class _DummyRas:
    def check_initialized(self):
        return None


def _write_plan(path, default_code=0, area_code=0):
    path.write_text(
        "\n".join(
            [
                "Plan Title=2D Equations",
                "Program Version=6.60",
                "Short Identifier=2DEq",
                "Geom File=g01",
                "Flow File=u01",
                "UNET D2 Equation= %d " % default_code,
                "UNET D2 TotalICTime=",
                "UNET D2 Name=Area A          ",
                "UNET D2 Equation= %d " % area_code,
                "UNET D2 TotalICTime=2",
                "UNET D2 Name=Area B          ",
                "UNET D2 Equation= %d " % area_code,
                "UNET D2 TotalICTime=2",
                "DSS File=dss",
            ]
        )
        + "\n",
        encoding="utf-8",
    )


@pytest.mark.parametrize(
    "value",
    [
        2,
        2.0,
        np.int64(2),
        Decimal(2),
        "2",
        "SWE-EM",
        "swe-em",
        " SWE_EM ",
        "SWE EM",
        "SWE-EM (stricter momentum)",
    ],
)
def test_swe_em_aliases_normalize_to_code_2(value):
    assert RasPlan._normalize_2d_equation_set(value) == 2


@pytest.mark.parametrize(
    "value,expected",
    [
        (0, 0),
        ("DWE", 0),
        ("Diffusion Wave", 0),
        (1, 1),
        ("SWE-ELM", 1),
        ("SWE ELM", 1),
        ("SWE-ELM (original/faster)", 1),
        # Legacy aliases keep their pre-SWE-EM meaning.
        ("SWE", 1),
        ("Shallow Water", 1),
        ("Full Momentum", 1),
    ],
)
def test_existing_aliases_keep_their_codes(value, expected):
    assert RasPlan._normalize_2d_equation_set(value) == expected


def test_code_to_name_is_the_canonical_inverse_of_the_aliases():
    assert RasPlan.TWO_D_EQUATION_CODE_TO_NAME == {
        0: "DWE",
        1: "SWE-ELM",
        2: "SWE-EM",
    }
    for code, name in RasPlan.TWO_D_EQUATION_CODE_TO_NAME.items():
        assert RasPlan._normalize_2d_equation_set(name) == code
        assert RasPlan._normalize_2d_equation_set(code) == code


@pytest.mark.parametrize("value", ["SWE-XX", "", "SWE-EM2", 99, -1, 2.5, Decimal("2.5")])
def test_unknown_values_raise_helpful_value_error(value):
    with pytest.raises(ValueError):
        RasPlan._normalize_2d_equation_set(value)


def test_unknown_name_error_lists_swe_em():
    with pytest.raises(ValueError, match="SWE-EM") as excinfo:
        RasPlan._normalize_2d_equation_set("not an equation set")
    assert "SWE-ELM" in str(excinfo.value)
    assert "DWE" in str(excinfo.value)


@pytest.mark.parametrize("value", [True, False])
def test_boolean_values_are_rejected_with_the_full_value_list(value):
    with pytest.raises(ValueError, match="SWE-EM"):
        RasPlan._normalize_2d_equation_set(value)


def test_option_formatter_and_coercer_round_trip_swe_em():
    assert RasPlan._format_2d_option_value("equation_set", "SWE-EM") == "2"
    assert RasPlan._format_2d_option_value("equation_set", 2) == "2"
    assert RasPlan._coerce_2d_option_value("equation_set", "2") == "SWE-EM"
    assert RasPlan._coerce_2d_option_value("equation_set", " 2 ") == "SWE-EM"
    assert RasPlan._coerce_2d_option_value("equation_set", "SWE-EM") == "SWE-EM"


def test_set_2d_equation_set_writes_code_2_and_reads_back_swe_em(tmp_path):
    plan_path = tmp_path / "Project.p01"
    _write_plan(plan_path)

    assert RasPlan.set_2d_equation_set(plan_path, "SWE-EM", ras_object=_DummyRas())

    lines = plan_path.read_text(encoding="utf-8").splitlines()
    # Default block untouched, both named areas switched.
    assert lines[5] == "UNET D2 Equation= 0 "
    assert lines[8] == "UNET D2 Equation= 2 "
    assert lines[11] == "UNET D2 Equation= 2 "

    options = RasPlan.get_2d_flow_options(plan_path, ras_object=_DummyRas())
    assert options["default"]["equation_set"] == "DWE"
    assert [area["equation_set"] for area in options["areas"]] == ["SWE-EM", "SWE-EM"]


def test_set_2d_equation_set_is_idempotent_for_swe_em(tmp_path):
    plan_path = tmp_path / "Project.p01"
    _write_plan(plan_path)

    assert RasPlan.set_2d_equation_set(plan_path, "SWE-EM", ras_object=_DummyRas())
    first = plan_path.read_bytes()
    assert RasPlan.set_2d_equation_set(plan_path, 2, ras_object=_DummyRas())
    assert plan_path.read_bytes() == first
    assert RasPlan.set_2d_equation_set(plan_path, "swe_em", ras_object=_DummyRas())
    assert plan_path.read_bytes() == first


def test_equation_set_round_trips_every_code_through_the_plan_file(tmp_path):
    plan_path = tmp_path / "Project.p01"
    _write_plan(plan_path)

    for name in ("SWE-EM", "SWE-ELM", "DWE", "SWE-EM"):
        assert RasPlan.set_2d_equation_set(plan_path, name, ras_object=_DummyRas())
        options = RasPlan.get_2d_flow_options(plan_path, ras_object=_DummyRas())
        assert all(area["equation_set"] == name for area in options["areas"])


def test_swe_em_applies_to_a_single_named_area(tmp_path):
    plan_path = tmp_path / "Project.p01"
    _write_plan(plan_path)

    assert RasPlan.set_2d_equation_set(
        plan_path, "SWE-EM", mesh_name="Area B", ras_object=_DummyRas()
    )

    options = RasPlan.get_2d_flow_options(plan_path, ras_object=_DummyRas())
    by_name = {area["name"]: area["equation_set"] for area in options["areas"]}
    assert by_name == {"Area A": "DWE", "Area B": "SWE-EM"}


def test_get_2d_flow_options_reads_code_2_from_an_existing_plan(tmp_path):
    plan_path = tmp_path / "Project.p01"
    _write_plan(plan_path, default_code=2, area_code=2)

    options = RasPlan.get_2d_flow_options(plan_path, ras_object=_DummyRas())

    assert options["default"]["equation_set"] == "SWE-EM"
    assert [area["equation_set"] for area in options["areas"]] == ["SWE-EM", "SWE-EM"]


def test_set_2d_flow_options_accepts_swe_em_with_other_options(tmp_path):
    plan_path = tmp_path / "Project.p01"
    _write_plan(plan_path)

    assert RasPlan.set_2d_flow_options(
        plan_path,
        equation_set="SWE-EM",
        initial_conditions_time_hours=3,
        ras_object=_DummyRas(),
    )

    options = RasPlan.get_2d_flow_options(plan_path, ras_object=_DummyRas())
    assert options["areas"][0]["equation_set"] == "SWE-EM"
    assert options["areas"][0]["initial_conditions_time_hours"] == 3.0


def test_set_2d_equation_set_rejects_unknown_value_without_touching_the_plan(tmp_path):
    plan_path = tmp_path / "Project.p01"
    _write_plan(plan_path)
    before = plan_path.read_bytes()

    with pytest.raises(ValueError, match="SWE-EM"):
        RasPlan.set_2d_equation_set(plan_path, "SWE-NOPE", ras_object=_DummyRas())

    assert plan_path.read_bytes() == before


def test_hdfplan_reports_swe_em_from_the_hdf_attribute(tmp_path):
    hdf_path = tmp_path / "Project.p01.hdf"
    with h5py.File(hdf_path, "w") as hdf:
        plan_data = hdf.create_group("Plan Data")
        info = plan_data.create_group("Plan Information")
        info.attrs["Program Version"] = np.bytes_("6.60")
        params = plan_data.create_group("Plan Parameters")
        params.attrs["2D Names"] = np.array([b"Area A", b"Area B", b"Area C"])
        params.attrs["2D Equation Set"] = np.array([b"SWE-EM", b"SWE-ELM", b"Diffusion Wave"])

    options = HdfPlan.get_2d_flow_options(hdf_path)

    assert [area["equation_set"] for area in options["areas"]] == [
        "SWE-EM",
        "SWE-ELM",
        "DWE",
    ]
