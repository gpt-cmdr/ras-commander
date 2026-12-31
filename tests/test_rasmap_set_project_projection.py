"""RasMap.set_project_projection.

Most tests use a small text-only project. The Chippewa_2D tests use the public
example and are skipped when its archive is not already on this machine; they
never download it.
"""

import re
import shutil
import sys
import threading
from pathlib import Path

import pytest

pyproj = pytest.importorskip("pyproj")


def _references(rasmap: Path) -> list[str]:
    text = rasmap.read_text(encoding="utf-8", errors="replace")
    return re.findall(r'<RASProjectionFilename Filename="([^"]*)"', text)


RASMAP = """<RASMapper>
  <Version>2.0.0</Version>
  <RASProjectionFilename Filename="..\\Elsewhere\\Missing.prj" />
  <Geometries Checked="True" />
</RASMapper>
"""


@pytest.fixture
def small(tmp_path):
    """An initialized project with one .rasmap and no geometry or terrain."""
    from ras_commander import RasPrj

    folder = tmp_path / "Model"
    folder.mkdir()
    (folder / "Model.prj").write_text("Proj Title=Model\nEnglish Units\n", encoding="utf-8")
    (folder / "Model.rasmap").write_text(RASMAP, encoding="utf-8")
    project = RasPrj()
    project.initialize(folder, "Ras.exe")
    return project


def _snapshot(folder: Path) -> dict:
    return {
        path.relative_to(folder).as_posix(): path.read_bytes()
        for path in folder.rglob("*") if path.is_file()
    }


def _epsg(prj: Path):
    return pyproj.CRS.from_wkt(prj.read_text(encoding="utf-8")).to_epsg(min_confidence=20)


def _set(project, crs=26915, **kwargs):
    from ras_commander import RasMap

    return RasMap.set_project_projection(crs, ras_object=project, **kwargs)


def test_replaces_missing_reference_and_refreshes(small):
    folder = small.project_folder
    prj = _set(small)

    assert prj == folder / "Projection" / "Model_Projection.prj"
    assert _epsg(prj) == 26915
    assert _references(folder / "Model.rasmap") == [r".\Projection\Model_Projection.prj"]
    assert Path(small.rasmap_df.projection_path.iloc[0]) == prj
    assert small.project_crs == "EPSG:26915"
    assert not list(folder.rglob("*.tmp"))


def test_root_output_with_a_distinct_name_is_allowed(small):
    prj = _set(small, projection_filename="utm15", subfolder=None)
    assert prj == small.project_folder / "utm15.prj"
    assert _references(small.project_folder / "Model.rasmap") == [r".\utm15.prj"]


def test_project_files_are_never_overwritten(small):
    folder = small.project_folder
    (folder / "Other.prj").write_text("Proj Title=Other\n", encoding="utf-8")
    before = _snapshot(folder)
    for options in (
        {"projection_filename": "Model", "subfolder": None},
        {"projection_filename": "MODEL.PRJ" if sys.platform == "win32" else "Model.prj",
         "subfolder": "."},
        {"projection_filename": "../Model", "subfolder": "Projection"},
        {"projection_filename": "Other", "subfolder": None},
    ):
        with pytest.raises(ValueError, match="overwrite the HEC-RAS project file"):
            _set(small, **options)
    assert _snapshot(folder) == before


def test_paths_outside_the_project_are_rejected(small, tmp_path):
    outside = tmp_path / "Outside"
    before = _snapshot(tmp_path)
    for options in (
        {"subfolder": ".."},
        {"subfolder": str(outside)},
        {"projection_filename": "../../escape"},
        {"projection_filename": str(outside / "escape.prj")},
        # A sibling whose name starts with the project folder's name.
        {"subfolder": "../Model2"},
    ):
        with pytest.raises(ValueError, match="inside the project folder"):
            _set(small, **options)
    assert _snapshot(tmp_path) == before
    assert not outside.exists()


def test_selected_rasmap_is_updated_and_refreshed(small):
    folder = small.project_folder
    selected = folder / "Alternate.rasmap"
    selected.write_text(RASMAP, encoding="utf-8")
    canonical = (folder / "Model.rasmap").read_bytes()

    prj = _set(small, rasmap_path=selected)

    assert (folder / "Model.rasmap").read_bytes() == canonical
    assert _references(selected) == [r".\Projection\Model_Projection.prj"]
    assert Path(small.rasmap_df.projection_path.iloc[0]) == prj
    assert small.project_crs == "EPSG:26915"


@pytest.mark.parametrize("content, message", [
    ("<Other><Version>1</Version></Other>", "Not a RAS Mapper file"),
    ("<RASMapper><Version>", "Invalid .rasmap XML"),
])
def test_unusable_rasmap_is_rejected_unchanged(small, content, message):
    (small.project_folder / "Model.rasmap").write_text(content, encoding="utf-8")
    before = _snapshot(small.project_folder)
    with pytest.raises(ValueError, match=message):
        _set(small)
    assert _snapshot(small.project_folder) == before


@pytest.mark.parametrize("body", [
    '<Nested><RASProjectionFilename Filename="a.prj" /></Nested><Version>2</Version>',
    '<RASProjectionFilename Filename="a.prj" /><RASProjectionFilename Filename="b.prj" />',
    '<Nested><RASProjectionFilename Filename="a.prj" /></Nested>'
    '<RASProjectionFilename Filename="b.prj" /><RASProjectionFilename Filename="c.prj" />',
])
def test_one_direct_reference_remains(small, body):
    import xml.etree.ElementTree as ET

    rasmap = small.project_folder / "Model.rasmap"
    rasmap.write_text(f"<RASMapper>{body}<Geometries /></RASMapper>", encoding="utf-8")
    prj = _set(small)
    root = ET.parse(rasmap).getroot()
    assert len(list(root.iter("RASProjectionFilename"))) == 1
    assert root.find("RASProjectionFilename") is not None
    assert root.find("Geometries") is not None
    assert Path(small.rasmap_df.projection_path.iloc[0]) == prj


def test_rejects_unknown_projection(small):
    before = _snapshot(small.project_folder)
    with pytest.raises(ValueError, match="Cannot interpret projection"):
        _set(small, "not a crs")
    assert _snapshot(small.project_folder) == before


@pytest.mark.parametrize("already_set", [False, True])
def test_failed_rasmap_write_keeps_both_files(small, monkeypatch, already_set):
    """Covers a new .prj and one that the .rasmap already references."""
    if already_set:
        _set(small, 26915)
    before = _snapshot(small.project_folder)
    module = sys.modules["ras_commander.RasMap"]
    publish = module._publish_ras_bytes

    def fail_on_rasmap(path, data):
        if path.suffix == ".rasmap":
            raise OSError("disk full")
        publish(path, data)

    monkeypatch.setattr(module, "_publish_ras_bytes", fail_on_rasmap)
    with pytest.raises(OSError, match="disk full"):
        _set(small, 26916)
    assert _snapshot(small.project_folder) == before


def test_intervening_rasmap_edit_is_kept(small, monkeypatch):
    rasmap = small.project_folder / "Model.rasmap"
    edited = RASMAP.replace("True", "False").encode("utf-8")
    module = sys.modules["ras_commander.RasMap"]
    publish = module._publish_ras_bytes

    def edit_then_publish(path, data):
        publish(path, data)
        if path.suffix == ".prj":
            rasmap.write_bytes(edited)

    monkeypatch.setattr(module, "_publish_ras_bytes", edit_then_publish)
    with pytest.raises(RuntimeError, match="changed by another program"):
        _set(small)
    assert rasmap.read_bytes() == edited
    assert not (small.project_folder / "Projection" / "Model_Projection.prj").exists()


def test_parallel_calls_agree_on_one_projection(small):
    errors = []

    def run(code):
        try:
            _set(small, code)
        except Exception as exc:  # pragma: no cover - reported below
            errors.append(exc)

    threads = [threading.Thread(target=run, args=(code,)) for code in (26914, 26915, 26916)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == []
    prj = small.project_folder / "Projection" / "Model_Projection.prj"
    assert small.project_crs == f"EPSG:{_epsg(prj)}"


def test_projection_path_is_checked_while_no_other_call_is_writing(small, monkeypatch):
    # On Windows, resolving a file that another call is creating can look like a
    # path outside the project, so the check must hold the update lock.
    from ras_commander.geom.GeomProjection import GeomProjection

    lock = sys.modules["ras_commander.RasMap"]._PROJECT_PROJECTION_LOCK
    check = GeomProjection._destination_projection_path
    held = []

    def record(*args, **kwargs):
        held.append(lock.locked())
        return check(*args, **kwargs)

    monkeypatch.setattr(GeomProjection, "_destination_projection_path", staticmethod(record))
    _set(small)
    assert held == [True]


@pytest.fixture(scope="module")
def chippewa_source(tmp_path_factory):
    from ras_commander import RasExamples

    if RasExamples._zip_file_path is None:
        RasExamples._find_zip_file()
    if RasExamples._zip_file_path is None:
        pytest.skip("HEC-RAS example archive is not available locally")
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

    RasMap.set_project_projection(project.project_crs, ras_object=project)

    lines = rasmap.read_text(encoding="utf-8").splitlines()
    version = next(i for i, line in enumerate(lines) if "<Version>" in line)
    assert "<RASProjectionFilename" in lines[version + 1]
