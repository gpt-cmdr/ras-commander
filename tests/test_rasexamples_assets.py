"""Example-project downloads use HEC's actual release tag and asset per version."""

import pytest

from ras_commander import RasExamples
import importlib

examples_module = importlib.import_module("ras_commander.RasExamples")


@pytest.mark.parametrize("version, suffix", [
    ("6.1", "1.0.21/Example_Projects.zip"),
    ("6.3.1", "1.0.25/HEC-RAS_63_Example_Projects.zip"),
    ("6.4.1", "1.0.28/HEC-RAS_64_Example_Projects.zip"),
    ("6.6", "1.0.33/Example_Projects_6_6.zip"),
    ("7.0", "1.0.45/Example_Projects_7_0.zip"),
    ("7.0.2", "1.0.48/Example_Projects_7_0_2.zip"),
])
def test_hosted_versions_download_their_own_asset(tmp_path, monkeypatch, version, suffix):
    requested = []

    class Stop(Exception):
        pass

    def get(url, stream=False, timeout=None):
        requested.append(url)
        raise Stop

    monkeypatch.setattr(RasExamples, "_user_data_dir", tmp_path)
    # get_example_projects() points _zip_file_path into the temporary directory.
    monkeypatch.setattr(RasExamples, "_zip_file_path", None)
    monkeypatch.setattr(examples_module, "_require_requests", lambda: None)
    monkeypatch.setattr(examples_module.requests, "get", get)
    with pytest.raises(Stop):
        RasExamples.get_example_projects(version)
    assert requested == [RasExamples.base_url + suffix]


@pytest.mark.parametrize("version", ["5.0.7", "4.1", "6.0"])
def test_installer_only_versions_explain_where_examples_are(version):
    with pytest.raises(ValueError, match="ship inside the installer"):
        RasExamples.get_example_projects(version)


@pytest.mark.parametrize("wrapper", ["", "7.0.2 Examples/"])
def test_extract_project_reads_archives_with_and_without_a_wrapper_folder(
    tmp_path, monkeypatch, wrapper
):
    """HEC's 7.0.2 archive adds a top-level "7.0.2 Examples/" folder."""
    import zipfile

    archive = tmp_path / "Example_Projects.zip"
    members = [
        "1D Unsteady Flow Hydraulics/JunctionHydraulics/JunctionHydraulics.prj",
        "1D Unsteady Flow Hydraulics/JunctionHydraulics/JunctionHydraulics.p04",
        "2D Unsteady Flow Hydraulics/Muncie/Muncie.prj",
    ]
    with zipfile.ZipFile(archive, "w") as zf:
        for member in members:
            zf.writestr(wrapper + member, "Proj Title=x\n")
    monkeypatch.setattr(RasExamples, "_zip_file_path", archive)
    monkeypatch.setattr(RasExamples, "csv_file_path", tmp_path / "index.csv")
    monkeypatch.setattr(RasExamples, "_folder_df", None)
    RasExamples._load_project_data()

    assert set(RasExamples._folder_df["Category"]) == {
        "1D Unsteady Flow Hydraulics",
        "2D Unsteady Flow Hydraulics",
    }
    extracted = RasExamples.extract_project(
        "JunctionHydraulics", output_path=tmp_path / "out"
    )
    assert sorted(p.name for p in extracted.iterdir()) == [
        "JunctionHydraulics.p04",
        "JunctionHydraulics.prj",
    ]
