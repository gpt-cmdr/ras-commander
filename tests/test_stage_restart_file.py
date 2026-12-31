from pathlib import Path

import pytest

from ras_commander import RasExamples, RasPrj, RasUnsteady, RasUtils, init_ras_project


def test_stage_restart_file_on_public_example(tmp_path):
    RasExamples._find_zip_file()
    archive = RasExamples._zip_file_path
    if archive is None or not Path(archive).is_file():
        pytest.skip("The HEC-RAS example archive is not cached")

    model = RasExamples.extract_project("Muncie", output_path=tmp_path)
    ras = init_ras_project(model, "7.0.2", ras_object=RasPrj(), hide_intro=True)
    plan = ras.plan_df.dropna(subset=["unsteady_number"]).iloc[0]
    flow = Path(plan["Flow Path"])
    save_dir = tmp_path / "seed"
    save_dir.mkdir()
    source = save_dir / "Muncie.p01.01JAN2000 0030.rst"
    # Staging treats the payload as opaque. Native compute qualifies the format separately.
    source.write_bytes(b"\x00\xfe\x01public-example-stage-regression")
    staged = RasUnsteady.stage_restart_file(flow, source, ras_object=ras)
    assert staged == RasUtils.safe_resolve(flow).with_name(source.name)
    assert staged.read_bytes() == source.read_bytes()
    settings = RasUnsteady.get_restart_settings(flow)
    assert settings["use_restart"] is True
    assert settings["restart_filename"] == source.name

    assert RasUnsteady.stage_restart_file(flow, source, ras_object=ras) == staged
    source.write_bytes(b"new payload at the same basename")
    before = flow.read_bytes()
    with pytest.raises(FileExistsError, match="A different restart file already exists"):
        RasUnsteady.stage_restart_file(flow, source, ras_object=ras)
    assert flow.read_bytes() == before
    assert staged.read_bytes() == b"\x00\xfe\x01public-example-stage-regression"

    spaced_source = save_dir / " leading space.rst"
    spaced_source.write_bytes(b"checkpoint bytes")
    with pytest.raises(ValueError, match="valid restart filename"):
        RasUnsteady.stage_restart_file(flow, spaced_source, ras_object=ras)
    assert not flow.with_name(spaced_source.name).exists()
    assert flow.read_bytes() == before
