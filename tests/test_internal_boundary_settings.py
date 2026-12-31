"""Plan option and text geometry regressions using HEC-RAS example projects."""

import re

import pytest

from ras_commander import RasExamples, RasPlan
from ras_commander.geom import GeomBridge, GeomCulvert


@pytest.fixture
def culvert_example(tmp_path):
    return RasExamples.extract_project("Culvert Hydraulics", output_path=tmp_path)


def test_internal_boundary_table_option_round_trip(culvert_example):
    plan = culvert_example / "Beav_Culvert.p01"
    key = rb"(?m)^UNET Use Existing IB Tables=[^\r\n]*"
    original = plan.read_bytes()
    assert RasPlan.get_use_existing_ib_tables(plan) is True

    RasPlan.set_use_existing_ib_tables(str(plan), False)
    disabled = plan.read_bytes()
    assert re.search(key, disabled)[0].split(b"=")[1].strip() == b"0"
    assert RasPlan.get_use_existing_ib_tables(plan) is False

    RasPlan.set_use_existing_ib_tables(plan, True)
    assert RasPlan.get_use_existing_ib_tables(plan) is True
    assert re.sub(key, b"", plan.read_bytes()) == re.sub(key, b"", original)

    plan.write_bytes(re.sub(key, b"UNET Use Existing IB Tables=1", original))
    assert RasPlan.get_use_existing_ib_tables(plan) is True

    missing = re.sub(key, b"", original)
    plan.write_bytes(missing)
    assert RasPlan.get_use_existing_ib_tables(plan) is None
    RasPlan.set_use_existing_ib_tables(plan, False)
    assert RasPlan.get_use_existing_ib_tables(plan) is False
    assert len(re.findall(key, plan.read_bytes())) == 1


@pytest.mark.parametrize("editor", ["culvert", "bridge_htab"])
@pytest.mark.parametrize("has_existing_stamp", [True, False])
def test_structure_writer_stamps_only_the_edited_node(culvert_example, editor, has_existing_stamp):
    geom = culvert_example / "Beav_Culvert.g01"
    stamp = rb"(?m)^Node Last Edited Time=([^\r\n]+)"
    old = b"Nov/15/2002 14:05:50"
    source = geom.read_bytes()
    old_line = b"Node Last Edited Time=" + old + b"\r\n"
    assert source.count(old_line) == 1
    if not has_existing_stamp:
        source = source.replace(old_line, b"", 1)
        geom.write_bytes(source)

    location = ("Beaver Creek", "Kentwood", "5.4")
    if editor == "culvert":
        GeomCulvert.set_culvert(geom, *location, culvert_index=0, Length=45)
    else:
        GeomBridge.set_htab(geom, *location, hw_max=225, validate=False)

    edited = geom.read_bytes()
    new_stamp = re.search(
        rb"(?m)^Type RM Length L Ch R = 2 ,5\.4[ ,]*\r\n"
        rb"Node Last Edited Time=([^\r\n]+)", edited,
    )[1]
    assert re.fullmatch(rb"[A-Z][a-z]{2}/\d{2}/\d{4} \d{2}:\d{2}:\d{2}", new_stamp)
    assert new_stamp != old
    assert edited.count(b"Node Last Edited Time=" + new_stamp) == 1
    assert [time for time in re.findall(stamp, edited) if time != new_stamp] == [
        time for time in re.findall(stamp, source) if time != old
    ]


def test_missing_explicit_plan_path_is_not_read_as_a_plan_number(culvert_example):
    """A nonexistent ``Other.p01`` must not resolve to the project's plan 01."""
    from ras_commander import RasPrj, init_ras_project

    ras = init_ras_project(culvert_example, "7.0", ras_object=RasPrj(), load_results_summary=False)
    plan = culvert_example / "Beav_Culvert.p01"
    original = plan.read_bytes()
    missing = culvert_example / "Other.p01"

    for value in (missing, str(missing), "Other.p01"):
        with pytest.raises(FileNotFoundError):
            RasPlan.get_use_existing_ib_tables(value, ras_object=ras)
        with pytest.raises(FileNotFoundError):
            RasPlan.set_use_existing_ib_tables(value, False, ras_object=ras)

    assert plan.read_bytes() == original
    assert RasPlan.get_use_existing_ib_tables("01", ras_object=ras) is True
