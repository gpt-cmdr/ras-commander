"""RasMap.set_project_projection on the public Chippewa_2D example."""

import re
import shutil
from pathlib import Path

import pytest

pyproj = pytest.importorskip("pyproj")


def _references(rasmap: Path) -> list[str]:
    text = rasmap.read_text(encoding="utf-8", errors="replace")
    return re.findall(r'<RASProjectionFilename Filename="([^"]*)"', text)


@pytest.fixture(scope="module")
def chippewa_source(tmp_path_factory):
    from ras_commander import RasExamples

    out = tmp_path_factory.mktemp("chippewa")
    source = RasExamples.extract_project("Chippewa_2D", output_path=out)
    return source[0] if isinstance(source, list) else source


def _clone(source: Path, tmp_path: Path):
    from ras_commander import RasPrj, init_ras_project

    clone = tmp_path / "Chippewa_2D"
    shutil.copytree(source, clone)
    project = RasPrj()
    init_ras_project(clone, ras_object=project, hide_intro=True)
    return project, clone / f"{project.project_name}.rasmap"


@pytest.mark.slow
def test_replaces_out_of_project_reference_with_terrain_crs(chippewa_source, tmp_path):
    from ras_commander import RasMap

    project, rasmap = _clone(chippewa_source, tmp_path)
    # The shipped reference points outside the project to a file that is absent.
    assert _references(rasmap)[0].startswith(".." + "\\")
    terrain_crs = project.project_crs
    assert project.project_crs_source == "terrain_hdf"

    prj = RasMap.set_project_projection(terrain_crs, ras_object=project)

    assert prj == rasmap.parent / "Projection" / "Chippewa_2D_Projection.prj"
    assert _references(rasmap) == [r".\Projection\Chippewa_2D_Projection.prj"]
    assert pyproj.CRS.from_wkt(prj.read_text()).equals(pyproj.CRS.from_wkt(terrain_crs))
    assert Path(project.rasmap_df.projection_path.iloc[0]) == prj
    assert project.project_crs_status == "resolved"


@pytest.mark.slow
def test_conflicting_projection_is_written_and_reported(chippewa_source, tmp_path):
    from ras_commander import RasMap

    project, rasmap = _clone(chippewa_source, tmp_path)
    prj = RasMap.set_project_projection(
        26915, ras_object=project, projection_filename="utm15", subfolder=None
    )

    assert prj == rasmap.parent / "utm15.prj"
    assert _references(rasmap) == [r".\utm15.prj"]
    assert project.project_crs is None
    assert project.project_crs_status == "conflict"


@pytest.mark.slow
def test_inserts_missing_element_after_version(chippewa_source, tmp_path):
    from ras_commander import RasMap

    project, rasmap = _clone(chippewa_source, tmp_path)
    text = rasmap.read_text(encoding="utf-8")
    rasmap.write_bytes(
        re.sub(r"\s*<RASProjectionFilename[^>]*/>", "", text).encode("utf-8")
    )
    assert _references(rasmap) == []

    RasMap.set_project_projection(project.project_crs or "EPSG:5070", ras_object=project)

    lines = rasmap.read_text(encoding="utf-8").splitlines()
    version = next(i for i, line in enumerate(lines) if "<Version>" in line)
    assert "<RASProjectionFilename" in lines[version + 1]


def test_rejects_unknown_projection(chippewa_source, tmp_path):
    from ras_commander import RasMap

    project, rasmap = _clone(chippewa_source, tmp_path)
    before = rasmap.read_bytes()
    with pytest.raises(ValueError, match="Cannot interpret projection"):
        RasMap.set_project_projection("not a crs", ras_object=project)
    assert rasmap.read_bytes() == before
