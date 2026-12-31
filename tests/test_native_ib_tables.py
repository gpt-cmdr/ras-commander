"""Opt-in native regression for cached internal-boundary structure curves."""

import os
from pathlib import Path
import re
import shutil
import tempfile

import h5py
import numpy as np
import pytest

from ras_commander import RasCmdr, RasExamples, RasPlan, RasPrj, init_ras_project
from ras_commander.fast_hdf import read_attr, read_typed
from ras_commander.geom import GeomCulvert, GeomPreprocessor


LOCATION = ("Beaver Creek", "Kentwood", "5.4")
STAMP = rb"(?m)^Node Last Edited Time=Nov/15/2002 14:05:50(?=\r?$)"
CURVES = "Geometry/Structures/Property Tables/Beaver Creek, Kentwood (5.4)"


def _init(project, version):
    ras = RasPrj()
    init_ras_project(project, version, ras_object=ras, hide_intro=True)
    return ras


def _curves(path):
    with h5py.File(path, "r") as hdf:
        group = hdf[CURVES]
        structure = read_typed(hdf["Geometry/Structures/Attributes"])[0]
        dimensions = read_typed(hdf["Geometry/Structures/Culvert Groups/Attributes"])[0]
        return (
            read_typed(group["Values"]),
            read_attr(group, "Edited Date/Time"),
            structure["Last Edited"],
            (dimensions["Rise"], dimensions["Span"]),
        )


def _edit_culvert(geom):
    # Translate the two distinct input dimensions through the installed reader.
    # This keeps the regression independent of the culvert field-order fix.
    row = GeomCulvert.get_culverts(geom, *LOCATION).iloc[0]
    edited = {6: 5, 20: 18}
    GeomCulvert.set_culvert(geom, *LOCATION, culvert_index=0,
                           Span=edited[row.Span], Rise=edited[row.Rise])


@pytest.mark.real_ras
@pytest.mark.cross_version
def test_native_internal_boundary_table_reuse():
    root = os.getenv("RAS_COMMANDER_IB_TABLE_TEST_ROOT")
    if os.name != "nt" or not root:
        pytest.skip("Set RAS_COMMANDER_IB_TABLE_TEST_ROOT to run with HEC-RAS 6.4.1 and 7.0.2 on Windows")

    with tempfile.TemporaryDirectory(prefix="ib-tables-", dir=root) as scratch:
        scratch = Path(scratch)
        seed = RasExamples.extract_project("Culvert Hydraulics", output_path=scratch)
        legacy = scratch / "legacy"
        shutil.copytree(seed, legacy)
        ras = _init(legacy, "6.4.1")
        plan = RasPlan.get_plan_path("01", ras)
        geom = plan.with_suffix(".g01")
        hdf = plan.with_suffix(".g01.hdf")
        baseline_text = geom.read_bytes()
        assert len(re.findall(STAMP, baseline_text)) == 1
        assert RasPlan.get_use_existing_ib_tables(plan) is True
        initial = RasCmdr.compute_plan(
            "01", ras_object=ras, force_rerun=True, verify=True,
            num_cores=1, max_runtime=130, dialog_watchdog=False,
        )
        assert initial.success, initial.execution_details
        legacy_hdf = hdf
        original, original_stamp, _, dimensions = _curves(legacy_hdf)
        assert dimensions == (6, 20)
        output = {}

        for case in ("reuse", "forced_preprocessor", "edited_date", "forced_plan"):
            folder = scratch / case
            shutil.copytree(seed, folder)
            ras = _init(folder, "7.0.2")
            plan = RasPlan.get_plan_path("01", ras)
            geom = plan.with_suffix(".g01")
            hdf = plan.with_suffix(".g01.hdf")
            shutil.copy2(legacy_hdf, hdf)
            plan_before = plan.read_bytes()
            geom.write_bytes(baseline_text)
            _edit_culvert(geom)
            edited = geom.read_bytes()
            new_stamp = re.search(
                rb"(?m)^Type RM Length L Ch R = 2 ,5\.4[\x20,]*\r?\n"
                rb"Node Last Edited Time=([^\r\n]+)", edited,
            )[1]
            assert new_stamp != b"Nov/15/2002 14:05:50"
            if case != "edited_date":
                geom.write_bytes(edited.replace(
                    b"Node Last Edited Time=" + new_stamp,
                    b"Node Last Edited Time=Nov/15/2002 14:05:50", 1,
                ))

            if case == "forced_plan":
                result = RasCmdr.compute_plan(
                    "01", ras_object=ras, force_geompre=True, verify=True,
                    num_cores=1, max_runtime=130, dialog_watchdog=False,
                )
                assert result.success, result.execution_details
                np.testing.assert_array_equal(_curves(plan.with_suffix(".p01.hdf"))[0],
                                              _curves(hdf)[0])
            else:
                result = GeomPreprocessor.run_geometry_preprocessor(
                    "01", ras_object=ras, force=(case == "forced_preprocessor"),
                    clear_geompre=(case != "forced_preprocessor"),
                    max_wait=90, dialog_watchdog=False,
                )
                assert result.success, (result.error, result.completion_contract)
                assert result.completion_contract["plan_restored"]
                assert plan.read_bytes() == plan_before
            assert RasPlan.get_use_existing_ib_tables(plan) is True
            assert not list(folder.glob("*.structure-curves-*.bak"))
            values, curve_stamp, structure_stamp, dimensions = _curves(hdf)
            assert dimensions == (5, 18)
            assert curve_stamp == structure_stamp
            assert (curve_stamp != original_stamp) == (case == "edited_date")
            output[case] = values
            print(f"{case}: {len(values)} curve points, {curve_stamp.decode()}")

        assert len(original) == 811
        np.testing.assert_array_equal(output["reuse"], original)
        assert len(output["forced_preprocessor"]) == 862
        np.testing.assert_array_equal(output["edited_date"], output["forced_preprocessor"])
        np.testing.assert_array_equal(output["forced_plan"], output["forced_preprocessor"])
