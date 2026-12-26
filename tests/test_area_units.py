"""Areas, volumes and flows are in the unit that their name says, or refused.

The models are small HDF files that the public functions read from disk. Results are
compared with exact unit conversions. The rule that refuses a projection is tested in
``test_areal_scale.py``.
"""

import inspect
import shutil
import sys
from pathlib import Path
from typing import NamedTuple

import h5py
import numpy as np
import pytest
import rasterio
from pyproj import CRS
from rasterio.transform import from_bounds
from shapely.geometry import LineString, box

from ras_commander import (
    HdfInfiltration, HdfResultsQuery, RasModPuls, RasPrj, init_ras_project, ras
)
from ras_commander._optional_deps import OptionalDependencyError
from ras_commander.hdf import HdfBenefitAreas

pytestmark = pytest.mark.synthetic_hdf_layout

GEOMETRY = "Geometry/2D Flow Areas/"
MESH = GEOMETRY + "Mesh/"
PLAN = "Plan Data/Plan Information"
OUTPUT = "Results/Unsteady/Output/Output Blocks/Base Output/"
SERIES = OUTPUT + "Unsteady Time Series/"
RESULTS = SERIES + "2D Flow Areas/Mesh/"
STEADY = "Results/Steady/Output/Output Blocks/Base Output/"
MAXIMUM = OUTPUT + "Summary Output/2D Flow Areas/Mesh/Maximum Water Surface"


class Site(NamedTuple):
    """A projection, the southwest corner of a model in it, and meters per unit."""

    crs: str
    x: float
    y: float
    metres: float

    @property
    def feet(self):
        """Feet per unit: US survey feet count as feet, so that an acre is 43,560."""
        return 1 / 0.3048 if self.metres == 1 else 1.0


UTM = Site("EPSG:26910", 550_000, 5_270_000, 1.0)  # Seattle
WASHINGTON = Site("EPSG:2285", 1_270_000, 230_000, 1200 / 3937)  # Seattle, US survey feet
ARIZONA = Site("EPSG:2223", 650_000, 900_000, 0.3048)  # Phoenix, international feet
WEB_MERCATOR = Site("EPSG:3857", -13_614_000, 6_040_000, 1.0)  # Seattle, areas 2.2 times too large
GEOGRAPHIC = Site("EPSG:4326", -122.3, 47.6, 1.0)


def _wkt(crs, version="WKT1_ESRI"):
    return CRS(crs).to_wkt(version)


def _stored(value):
    return np.bytes_(value.encode()) if isinstance(value, str) else value


def _model(folder, site, *, projection="site", root="site", flag="False", project=None):
    """Write Model.g01.hdf and its plans p01 and p02, and return the path of p01.

    The mesh is a row of four cells of 100 x 100 units that fill to a depth of 1 in three
    hours. In p02 the first cell is 1 lower and the second 1 higher. The keywords replace
    what states the projection and the unit system. As in HEC-RAS, the flag is False also
    in SI models.
    """
    if projection == "site":
        projection = _wkt(site.crs)
    if root == "site":
        root = "SI Units" if site.metres == 1 else "US Customary"
    x, y, side, row = site.x, site.y, 100.0, range(4)
    across = [(i, i + 5) for i in range(5)]  # face points of the faces
    along = [(i + k, i + k + 1) for k in (0, 5) for i in row]
    mesh = {
        "Perimeter": box(x, y, x + 4 * side, y + side).exterior.coords,
        "Cells Center Coordinate": [(x + side * (i + 0.5), y + side / 2) for i in row],
        "Cells Surface Area": np.full(4, side ** 2, "f4"),
        "Cells Minimum Elevation": np.zeros(4, "f4"),
        "Cells Face and Orientation Info": [(4 * i, 4) for i in row],
        "Cells Face and Orientation Values": [
            (face, 1) for i in row for face in (i, i + 1, i + 5, i + 9)
        ],
        "FacePoints Coordinate": [(x + side * i, y + side * j) for j in (0, 1) for i in range(5)],
        "Faces FacePoint Indexes": np.array(across + along, "i4"),
        "Faces Perimeter Info": np.zeros((13, 2), "i4"),
        "Faces Perimeter Values": np.empty((0, 2)),
    }
    depth = np.outer([0.25, 0.5, 0.75, 1.0], np.ones(4)).astype("f4")
    flow = np.zeros((4, 13), "f4")
    flow[:, :2] = [[1, -2], [2, -3], [3, -4], [4, -5]]

    for name in ("g01", "p01", "p02"):
        with h5py.File(folder / f"Model.{name}.hdf", "w") as hdf:
            hdf[GEOMETRY + "Attributes"] = np.array(
                [(b"Mesh", 4)], dtype=[("Name", "S16"), ("Cell Count", "<i4")]
            )
            for group, attribute, value in (
                ("/", "Projection", projection), ("/", "Units System", root), ("Geometry", "SI Units", flag)
            ):
                if value is not None:
                    hdf[group].attrs[attribute] = _stored(value)
            for dataset, values in mesh.items():
                hdf[MESH + dataset] = np.array(values)
            if name == "g01":
                continue
            plan = hdf.create_group(PLAN)
            plan.attrs["Geometry Filename"] = np.bytes_("Model.g01")
            hdf[SERIES + "Time Date Stamp"] = [f"01JAN2000 0{hour}:00:00".encode() for hour in range(4)]
            for dataset, values in (("Depth", depth), ("Water Surface", depth), ("Face Flow", flow)):
                hdf[RESULTS + dataset] = values
            highest = np.array([[10.0] * 4, [0.0] * 4], "f4")
            if name == "p02":
                highest[0, :2] += (-1, 1)
            hdf[MAXIMUM] = highest
    if project is not None:
        (folder / "Model.prj").write_text(f"Proj Title=Model\n{project}\n")
    return folder / "Model.p01.hdf"


def _set(path, group, attribute, value):
    with h5py.File(path, "a") as hdf:
        hdf[group].attrs[attribute] = _stored(value)


def _rasmap(folder, *projections, terrain=None, layer=None, project="Model"):
    """A RAS Mapper file that names projection files, a terrain and a land cover layer."""
    entries = [f'<RASProjectionFilename Filename="{name}"/>' for name in projections]
    if terrain:
        entries.append(f'<Terrains><Layer Name="Terrain" Filename="{terrain}"/></Terrains>')
    if layer:
        entries.append(f'<MapLayers><Layer Name="Soil" Filename="{layer}"/></MapLayers>')
    (folder / f"{project}.rasmap").write_text(f"<RASMapper>{''.join(entries)}</RASMapper>")


# Each function returns the feet per model unit that the public result implies. ``call``
# says how the path is passed.

CALLS = {
    "Path": lambda function, path, **others: function(path, **others),
    "str": lambda function, path, **others: function(str(path), **others),
    "Path-by-name": lambda function, path, **others: function(**{_first(function): path}, **others),
    "str-by-name": lambda function, path, **others: function(**{_first(function): str(path)}, **others),
}


def _first(function):
    return next(iter(inspect.signature(function).parameters))


def flood_extent(plan, call=CALLS["Path"], cells=4, **others):
    result = call(HdfResultsQuery.flood_extent, plan, **others)
    assert result["wet_cells"] == cells and result["max_depth"] == pytest.approx(1)  # model units
    assert result["wet_area_acres"] == pytest.approx(result["wet_area_sqft"] / 43560)
    return (result["wet_area_sqft"] / (cells * 1e4)) ** (1 / 2)


def storage_outflow(plan, call=CALLS["Path"], **others):
    with h5py.File(plan) as hdf:
        x, y = hdf[MESH + "Perimeter"][:].min(axis=0)
    line = LineString([(x - 50, y + 50), (x + 150, y + 50)])
    table = call(
        RasModPuls.extract_storage_outflow, plan, downstream_profile_line=line, plan_number="01",
        step_duration_hours=1, warmup_duration_hours=0, n_steps=3, distance_threshold=1, **others,
    )
    # At the last plateau the cells are 0.75 deep, and the flows 3 and -4 count as 7
    top = table.iloc[-1]
    feet = (top["storage_acft"] * 43560 / (0.75 * 4e4)) ** (1 / 3)
    assert top["outflow_cfs"] == pytest.approx(7 * feet ** 3)
    return feet


def benefit_areas(plan, call=CALLS["Path"], **others):
    result = call(
        HdfBenefitAreas.identify_benefit_areas, plan,
        proposed_hdf_path=plan.with_name("Model.p02.hdf"), **others,
    )
    square_feet = []
    for name in ("benefit_polygons", "rise_polygons"):
        (polygon,) = result[name].itertuples()
        assert polygon.geometry.area == pytest.approx(1e4)  # model units
        assert polygon.area_acres == pytest.approx(polygon.area_sqft / 43560)
        square_feet.append(polygon.area_sqft)
    assert square_feet[0] == pytest.approx(square_feet[1])
    return (square_feet[0] / 1e4) ** (1 / 2)


def _infiltration(function, plan, call=CALLS["Path"], layer_crs=None, **others):
    """Forest on the west quarter, else urban; soil A on the north third, else soil B."""
    pytest.importorskip("rasterstats")
    geometry, folder = plan.with_name("Model.g01.hdf"), plan.parent
    with h5py.File(geometry) as hdf:
        x, y = hdf[MESH + "Perimeter"][:].min(axis=0)
    north, west = np.mgrid[:60, :60]
    names = [f"{cover} : {soil}" for cover in ("Forest", "Urban") for soil in ("Soil A", "Soil B")]
    for name, classes, values in (
        ("landcover", (b"Forest", b"Urban"), np.where(west < 15, 1, 2)),
        ("soil", (b"Soil A", b"Soil B"), np.where(north < 20, 1, 2)),
    ):
        with h5py.File(folder / f"{name}.hdf", "w") as hdf:
            hdf["Raster Map"] = np.array(
                list(enumerate(classes, 1)), dtype=[("RasterValue", "<i4"), ("Name", "S32")]
            )
            hdf["Variables"] = np.array(
                [(pair.encode(), 70.0, 0.2, 0.1) for pair in names],
                dtype=[("Name", "S32"), ("Curve Number", "<f8"), ("Abstraction Ratio", "<f8"),
                       ("Minimum Infiltration Rate", "<f8")],
            )
        with rasterio.open(
            folder / f"{name}.tif", "w", driver="GTiff", width=60, height=60, count=1, dtype="uint8",
            crs=layer_crs, transform=from_bounds(x, y, x + 400, y + 100, 60, 60), nodata=0,
        ) as sink:
            sink.write(values.astype("uint8"), 1)

    table = call(
        getattr(HdfInfiltration, function), geometry,
        landcover_hdf_path=folder / "landcover.hdf", soil_hdf_path=folder / "soil.hdf", **others,
    )
    square_meters = table["area_sqm"].sum()
    shares = dict(zip(table[table.columns[1]], table["area_sqm"] / square_meters))
    assert shares == pytest.approx(dict(zip(names, (1 / 12, 2 / 12, 3 / 12, 6 / 12))))
    assert list(table["area_acres"]) == pytest.approx(list(table["area_sqm"] / 4046.8564224), rel=1e-5)
    return (square_meters / 4e4) ** (1 / 2) / 0.3048


def soil_stats(plan, *args, **others):
    return _infiltration("get_soil_raster_stats", plan, *args, **others)


def infiltration_stats(plan, *args, **others):
    return _infiltration("get_infiltration_stats", plan, *args, **others)


OF_PLANS = [flood_extent, storage_outflow, benefit_areas]
FUNCTIONS = OF_PLANS + [soil_stats, infiltration_stats]
NOTHING = {"projection": None, "root": None, "flag": None}


def _local(unit):
    return f"+proj=tmerc +lat_0=47 +lon_0=-122 +datum=NAD83 +units={unit} +type=crs"


# --------------------------------------------------------------------------
# Every function
# --------------------------------------------------------------------------


@pytest.mark.parametrize("function", FUNCTIONS)
@pytest.mark.parametrize("projection", ["site", None], ids=["projected", "unprojected"])
@pytest.mark.parametrize("site", [UTM, WASHINGTON, ARIZONA], ids=["meters", "US-feet", "feet"])
def test_results_are_in_the_unit_of_their_name(tmp_path, function, projection, site):
    units = "SI Units" if site is UTM else "English Units"
    plan = _model(tmp_path, site, projection=projection, project=units)

    assert function(plan) == pytest.approx(site.feet, rel=1e-5)


@pytest.mark.parametrize("function", FUNCTIONS)
@pytest.mark.parametrize("call", CALLS.values(), ids=CALLS)
def test_a_path_can_be_passed_in_every_way(tmp_path, monkeypatch, function, call):
    """An earlier fix gave empty infiltration tables for a text passed by name."""
    monkeypatch.chdir(tmp_path)
    for name, site in (("SI model, v1.2", UTM), ("feet", WASHINGTON)):
        (tmp_path / name).mkdir()
        for plan in (_model(tmp_path / name, site), Path(name, "..", name, "Model.p01.hdf")):
            assert function(plan, call) == pytest.approx(site.feet, rel=1e-5)


@pytest.mark.parametrize("function", [soil_stats, infiltration_stats])
def test_an_open_geometry_file_can_be_passed(tmp_path, function):
    plan = _model(tmp_path, WASHINGTON)
    with h5py.File(tmp_path / "Model.g01.hdf") as hdf:
        for name in ("Path", "Path-by-name"):
            assert function(plan, lambda statistics, _path, **others: CALLS[name](
                statistics, hdf, **others
            )) == pytest.approx(1, rel=1e-5)


def test_benefit_areas_are_converted_without_dissolving(tmp_path):
    assert benefit_areas(_model(tmp_path, UTM), dissolve=False) == pytest.approx(UTM.feet)


@pytest.mark.parametrize("function", FUNCTIONS)
@pytest.mark.parametrize(
    "site, evidence, error",
    [
        pytest.param(WEB_MERCATOR, {}, "does not preserve area here", id="Web-Mercator"),
        pytest.param(GEOGRAPHIC, {}, "is not projected", id="geographic"),
        pytest.param(WASHINGTON, NOTHING, "unit system of .* cannot be established", id="no-unit"),
        pytest.param(
            WASHINGTON, {"root": "SI Units"}, "@Units System 'SI Units' says SI", id="contradiction"
        ),
    ],
)
def test_areas_of_doubtful_unit_are_refused(tmp_path, function, site, evidence, error):
    """The infiltration functions return an empty table after many other errors."""
    with pytest.raises(ValueError, match=error):
        function(_model(tmp_path, site, **evidence))


# --------------------------------------------------------------------------
# What states the unit system
# --------------------------------------------------------------------------

DESCRIBED = "BEGIN DESCRIPTION:\nSI Units\nEND DESCRIPTION:\nEnglish Units"
KNOWN = {
    "projection-in-meters": (UTM, {"root": None, "flag": None}),
    "projection-in-feet": (WASHINGTON, {"root": None, "flag": None}),
    "projection-with-heights": (WASHINGTON._replace(crs="EPSG:2285+5703"), {}),
    "attribute": (UTM, {**NOTHING, "root": "SI Units"}),
    "attribute-in-other-words": (UTM, {**NOTHING, "root": "Metric"}),
    "flag": (UTM, {**NOTHING, "flag": "True"}),
    "flag-as-a-number": (UTM, {**NOTHING, "flag": 1.0}),
    "project-file": (WASHINGTON, {**NOTHING, "project": "English Units"}),
    "project-file-in-old-words": (UTM, {**NOTHING, "project": "SI Units=1"}),
    "project-file-not-its-description": (WASHINGTON, {**NOTHING, "project": DESCRIBED}),
    "project-file-despite-the-flag": (UTM, {"projection": None, "project": "SI Units"}),
}
UNKNOWN = {
    "default-flag": (WASHINGTON, {**NOTHING, "flag": "False"}),
    "default-Boolean-flag": (WASHINGTON, {**NOTHING, "flag": False}),
    "SI-and-default-flag": (UTM, {"projection": None}),
    "US-and-SI-flag": (WASHINGTON, {"projection": None, "flag": "True"}),
    "US-and-SI-project-file": (WASHINGTON, {"projection": None, "project": "SI Units"}),
    "US-in-a-meter-projection": (UTM, {"root": "US Customary"}),
    "projection-in-kilometers": (Site(_local("km"), 5, 60, 1000.0), {"root": None, "flag": None}),
    "unrecognized": (WASHINGTON, {"root": "Furlongs"}),
    "unrecognized-like-SI": (UTM, {**NOTHING, "root": "simulated"}),
    "unrecognized-like-US": (WASHINGTON, {**NOTHING, "root": "used"}),
    "unrecognized-project-file": (WASHINGTON, {"project": "SI Units=?"}),
    "project-file-with-both": (UTM, {"projection": None, "project": "SI Units\nEnglish Units"}),
}


@pytest.mark.parametrize("site, evidence", KNOWN.values(), ids=KNOWN)
def test_one_clear_statement_of_the_unit_system_is_enough(tmp_path, site, evidence):
    assert flood_extent(_model(tmp_path, site, **evidence)) == pytest.approx(site.feet)


@pytest.mark.parametrize("site, evidence", UNKNOWN.values(), ids=UNKNOWN)
def test_unclear_or_contradictory_statements_are_refused(tmp_path, site, evidence):
    """The flag alone is no evidence of feet: RAS Mapper leaves it False in SI models."""
    with pytest.raises(ValueError, match="unit system of Model.p01.hdf cannot be established"):
        flood_extent(_model(tmp_path, site, **evidence))


def test_the_default_flag_is_called_inconclusive(tmp_path):
    with pytest.raises(ValueError, match="'SI Units' says SI; .*@SI Units 'False' is inconclusive") as caught:
        flood_extent(_model(tmp_path, UTM, projection=None))
    assert "US Customary" not in str(caught.value)


@pytest.mark.parametrize("dataset, labels, site", [
    (RESULTS + "Water Surface", "m", UTM),
    (RESULTS + "Face Flow", "m^3/s", UTM),
    (RESULTS + "Depth", [b"ft", b"ft"], WASHINGTON),
    (MAXIMUM, [b"m", b"days"], UTM),
    (MAXIMUM, [b"ft", b"days"], WASHINGTON),
])
def test_result_labels_state_the_unit_system(tmp_path, dataset, labels, site):
    plan = _model(tmp_path, site, **NOTHING)
    _set(plan, dataset, "Units", labels)

    assert flood_extent(plan) == pytest.approx(site.feet)


@pytest.mark.parametrize("dataset, labels", [
    (RESULTS + "Water Surface", "m"),
    (RESULTS + "Depth", "feet"),
    (RESULTS + "Depth", ""),
    (RESULTS + "Depth", [b"ft", b"days"]),
    (RESULTS + "Face Flow", "ft"),
    (MAXIMUM, [b"m", b"days"]),
    (MAXIMUM, [b"ft", b"m"]),
    (MAXIMUM, [b"ft", b"yd", b"days"]),
    (MAXIMUM, [b"days", b"ft"]),
    (MAXIMUM, [b"days"]),
    (MAXIMUM, np.array([], "S4")),
    (STEADY + "Steady Profiles/2D Flow Areas/Mesh/Water Surface", "m"),
    (STEADY + "2D Flow Areas/Mesh/Water Surface", "m"),
])
def test_one_wrong_or_unknown_result_label_is_refused(tmp_path, dataset, labels):
    plan = _model(tmp_path, WASHINGTON)
    with h5py.File(plan, "a") as hdf:
        if dataset not in hdf:  # in a steady plan the depth comes from the water surface
            hdf[dataset] = np.ones((2, 4), "f4")
    assert flood_extent(plan) == 1

    _set(plan, dataset, "Units", labels)
    with pytest.raises(ValueError, match=f"cannot be established: .*{dataset.split('/')[-1]} in"):
        flood_extent(plan)


# --------------------------------------------------------------------------
# The files of the model
# --------------------------------------------------------------------------


@pytest.mark.parametrize("function", OF_PLANS)
@pytest.mark.parametrize(
    "name", ["Model.p01.hdf", "Model.p01.tmp.hdf", "Model.p1.hdf", "MODEL.P01.HDF", "archived.p01.hdf"]
)
def test_the_geometry_file_of_a_plan_counts_whatever_the_plan_is_called(tmp_path, function, name):
    plan = _model(tmp_path, UTM, projection=None, root=None, project="SI Units").rename(tmp_path / name)
    _set(plan, PLAN, "Geometry Filename", r"C:\Elsewhere\Model.g01")
    assert function(plan) == pytest.approx(UTM.feet)

    for attribute, value, error in (
        ("Units System", "US Customary", "g01.hdf/@Units System 'US Customary' says US"),
        ("Projection", _wkt("EPSG:3857"), "does not preserve area here"),
    ):
        _set(tmp_path / "Model.g01.hdf", "/", attribute, value)
        with pytest.raises(ValueError, match=error):
            function(plan)


@pytest.mark.parametrize("links", [
    {"Geometry Filename": "Model.g01.hdf"},
    {"Geometry File": "Model.g01"},
    {"Geom File": "g01"},
    {"geometry filename": r".\Geometry\MODEL.G01"},
    {"Geometry Filename": "Model.g02", "Geom File": "Model.g01"},
    {"Geometry Filename": "Model.g01", "Geom File": "Model.g02"},
    {},  # only the plan file names it
])
def test_the_geometry_file_counts_however_it_is_named(tmp_path, links):
    plan, geometry = _model(tmp_path, UTM), tmp_path / "Model.g01.hdf"
    with h5py.File(plan, "a") as hdf:
        del hdf[PLAN].attrs["Geometry Filename"]
        for key, name in links.items():
            hdf[PLAN].attrs[key] = np.bytes_(name)
            if "Geometry\\" in name:
                (tmp_path / "Geometry").mkdir()
                geometry = geometry.rename(tmp_path / "Geometry" / geometry.name)
    if not links:
        (tmp_path / "Model.p01").write_text("Plan Title=Model\n GEOM FILE = g01 \n")
        plan = plan.rename(tmp_path / "Model.p1 - Copy.hdf")
    assert flood_extent(plan) == pytest.approx(UTM.feet)

    _set(geometry, "/", "Projection", _wkt("EPSG:26911"))
    with pytest.raises(ValueError, match="projections of Model.* disagree.*10N.*11N"):
        flood_extent(plan)


@pytest.mark.parametrize("function", OF_PLANS)
@pytest.mark.parametrize("name, link, lines, neighbor", [
    ("Model", "Model.g01", "Geom File=g01", "g01.hdf"),
    ("Model", "Model.g01", "Geom File=01", "01.hdf"),
    ("Model", "Model.g01", "BEGIN DESCRIPTION:\nGeom File=g02\nEND DESCRIPTION:\nGeom File=g01", "Model.g02.hdf"),
    ("Model", r".\original\Model.g01", "", "Model.g01.hdf"),
    ("Archived", "Lost.g01", "", "Archived.g01.hdf"),
], ids=["token", "number", "description", "other-folder", "renamed-plan"])
def test_a_geometry_that_no_link_names_does_not_count(tmp_path, function, name, link, lines, neighbor):
    """One of another model, in meters, once made areas in feet 10.8 times too large."""
    plan = _model(tmp_path, WASHINGTON, projection=None, root=None).rename(tmp_path / f"{name}.p01.hdf")
    _set(plan, PLAN, "Geometry Filename", link)
    plan.with_suffix("").write_text(f"Plan Title=Model\n{lines}\n")
    for folder in ("original", "another"):
        (tmp_path / folder).mkdir()
    shutil.copy(tmp_path / "Model.g01.hdf", tmp_path / "original")
    _model(tmp_path / "another", ALBERS).with_name("Model.g01.hdf").replace(tmp_path / neighbor)
    with pytest.raises(ValueError, match="none of its files states it"):
        function(plan)

    (tmp_path / f"{name}.prj").write_text("Proj Title=Model\nEnglish Units\n")
    assert function(plan) == pytest.approx(1)


@pytest.mark.parametrize("link, lines", [
    ("Model.g01", "Geom File=g02"),
    (r"..\{}\Model.g01", "Geom File=g01\nGeom File=g02"),
], ids=["HDF-and-plan-file", "plan-file"])
def test_links_to_two_geometries_are_refused(tmp_path, link, lines):
    plan = _model(tmp_path, WASHINGTON)
    _set(plan, PLAN, "Geometry Filename", link.format(tmp_path.name))
    (tmp_path / "Model.p01").write_text(f"Plan Title=Model\n{lines}\n")
    assert flood_extent(plan) == 1  # there is no geometry 02

    shutil.copy(tmp_path / "Model.g01.hdf", tmp_path / "Model.g02.hdf")
    with pytest.raises(ValueError, match="Model.p01.hdf and its plan file name different geometries"):
        flood_extent(plan)
    assert infiltration_stats(plan) == pytest.approx(1, rel=1e-5)  # geometry 01 has no plan file


@pytest.mark.parametrize("named_in", ["HDF", "plan-file"])
def test_a_plan_speaks_for_the_geometry_that_it_names(tmp_path, named_in):
    """Checked alone, a geometry with only the default flag does not state its unit."""
    plan, geometry = _model(tmp_path, WASHINGTON, projection=None), tmp_path / "Model.g01.hdf"
    with h5py.File(plan, "a") as hdf:
        del hdf["Geometry"]
        if named_in == "plan-file":
            del hdf[PLAN].attrs["Geometry Filename"]
            (tmp_path / "Model.p01").write_text("Plan Title=Model\nGeom File=g01\n")
    with h5py.File(geometry, "a") as hdf:
        del hdf.attrs["Units System"]
    assert flood_extent(plan) == 1

    _set(geometry, "/", "Units System", "SI Units")
    with pytest.raises(ValueError, match="p01.hdf/@Units System 'US Customary' says US.*g01.hdf/@Units System 'SI"):
        flood_extent(plan)


def test_text_files_may_be_in_any_code_page(tmp_path):
    plan = _model(tmp_path, WASHINGTON, **NOTHING)
    (tmp_path / "Model.prj").write_bytes(b"\xef\xbb\xbfEnglish Units\r\nProj Title=\xc9tude\r\n")
    (tmp_path / "Model.p01").write_bytes(b"Plan Title=\xc9tude\r\nGeom File=g01\r\n")
    assert flood_extent(plan) == 1


@pytest.mark.parametrize("function", OF_PLANS)
@pytest.mark.parametrize("attribute, link", [
    ("Project Filename", r"C:\Elsewhere\Model.prj"), ("Geometry Filename", "Model.g01"),
])
@pytest.mark.parametrize("name", ["Model.prj", "Model.rasmap"])
def test_a_renamed_plan_does_not_hide_the_files_of_its_model(tmp_path, function, attribute, link, name):
    """They were skipped, although RAS Mapper's file could name a projection such as Web Mercator."""
    plan = _model(tmp_path, WASHINGTON, projection=None).rename(tmp_path / "Archived.p01.hdf")
    geometry = (tmp_path / "Model.g01.hdf").rename(tmp_path / "moved.hdf")
    _set(plan, PLAN, "Geometry Filename", "Archived.g01")
    _set(plan, PLAN, attribute, link)
    assert function(plan) == pytest.approx(1)  # nothing of the name Model is beside it

    _rasmap(tmp_path)
    (tmp_path / "Model.rasmap").rename(tmp_path / name)
    error = f"Archived.p01.hdf is not named after its model 'Model', but {name} is beside it"
    with pytest.raises(ValueError, match=error):
        function(plan)

    geometry.rename(tmp_path / "Model.g01.hdf")
    _set(plan, PLAN, "Geometry Filename", rf"..\{tmp_path.name}\Model.g01")
    assert function(plan) == pytest.approx(1)  # they count, as those of its geometry


def _damage(folder, name):
    (folder / name).write_bytes(b"\x00 damaged")


@pytest.mark.parametrize("change", [
    lambda folder: _damage(folder, "Model.g01.hdf"),
    lambda folder: _damage(folder, "Model.rasmap"),
    lambda folder: (_rasmap(folder, "a.prj"), (folder / "a.prj").write_text("PROJCS[")),
    lambda folder: _set(folder / "Model.p01.hdf", "/", "Projection", "PROJCS["),
], ids=["geometry", "RAS-Mapper-file", "projection-file", "attribute"])
def test_damaged_evidence_is_refused(tmp_path, change):
    plan = _model(tmp_path, UTM)
    change(tmp_path)

    with pytest.raises(ValueError, match="(?i)the (projection in|RAS Mapper file) .* cannot be read"):
        flood_extent(plan)


@pytest.mark.parametrize("change", [
    lambda folder, text: _set(folder / "Model.p01.hdf", "Geometry", "Projection", text),
    lambda folder, text: (_rasmap(folder, "a.prj"), (folder / "a.prj").write_text(text)),
    lambda folder, text: (_rasmap(folder, "missing.prj", "a.prj"), (folder / "a.prj").write_text(text)),
], ids=["group-of-the-HDF", "projection-file", "second-projection-file"])
def test_every_projection_of_the_model_counts(tmp_path, change):
    """The coordinates look right in the next UTM zone too, so only the files can tell."""
    plan = _model(tmp_path, UTM)
    change(tmp_path, _wkt(UTM.crs, "WKT2_2019"))
    assert flood_extent(plan) == pytest.approx(UTM.feet)

    change(tmp_path, _wkt("EPSG:26911"))
    with pytest.raises(ValueError, match="projections of Model.p01.hdf disagree.*10N.*11N"):
        flood_extent(plan)


def _albers(parallels="+lat_1=29.5 +lat_2=45.5", east=0, unit="m"):
    return f"+proj=aea +lat_0=23 +lon_0=-96 {parallels} +datum=NAD83 +x_0={east} +units={unit} +type=crs"


ALBERS = Site("EPSG:5070", -100_000, 700_000, 1.0)
EUROPE = Site("EPSG:3035", 4_000_000, 3_000_000, 1.0)  # defined with northings first
LOCAL = Site(_local("m"), 5_000, 60_000, 1.0)
AT_THE_ORIGIN = Site(_local("ft"), 0, 0, 0.3048)
WESTWARD = _wkt(LOCAL.crs, "WKT1_GDAL").replace('AXIS["Easting",EAST]', 'AXIS["Westing",WEST]')
WAYS = {
    "WKT1": (WASHINGTON, _wkt(WASHINGTON.crs, "WKT1_GDAL"), True),
    "WKT2": (WASHINGTON, _wkt(WASHINGTON.crs, "WKT2_2019"), True),
    "WKT2-with-heights": (WASHINGTON, _wkt("EPSG:2285+5703", "WKT2_2019"), True),
    "WKT2-of-2015": (UTM, _wkt(UTM.crs, "WKT2_2015"), True),
    "northings-first": (EUROPE, _wkt(EUROPE.crs, "WKT2_2019"), True),
    "Albers-without-a-name": (ALBERS, _wkt(_albers(), "WKT2_2019"), True),
    "Albers-with-swapped-parallels": (ALBERS, _wkt(_albers("+lat_1=45.5 +lat_2=29.5")), True),
    "NAD27": (UTM, _wkt("EPSG:26710"), False),
    "NAD83(2011)": (UTM, _wkt("EPSG:6339"), False),
    "WGS-84": (UTM, _wkt("EPSG:32610"), False),
    "axis-to-the-west": (LOCAL, WESTWARD, False),
    "10-cm-east": (ALBERS, _wkt(_albers(east=0.1)), False),
    "feet-for-meters": (ALBERS, _wkt(_albers(unit="us-ft")), False),
    "US-feet-for-feet": (AT_THE_ORIGIN, _wkt(_local("us-ft")), False),
}


@pytest.mark.parametrize("site, geometry, same", WAYS.values(), ids=WAYS)
def test_one_projection_may_be_written_in_several_ways(tmp_path, site, geometry, same):
    plan = _model(tmp_path, site)
    _set(tmp_path / "Model.g01.hdf", "/", "Projection", geometry)
    if same:
        assert flood_extent(plan) == pytest.approx(site.feet)
    else:
        with pytest.raises(ValueError, match="projections of Model.p01.hdf disagree"):
            flood_extent(plan)


@pytest.mark.parametrize("function", FUNCTIONS)
def test_a_missing_projection_file(tmp_path, function):
    """It is refused, unless an HDF or a terrain of the model has the projection."""
    _rasmap(tmp_path, r".\gis\missing.prj", terrain="Terrain.hdf")
    with pytest.raises(ValueError, match="names .*missing.prj, which is missing"):
        function(_model(tmp_path, WASHINGTON, projection=None))

    assert function(_model(tmp_path, WASHINGTON)) == pytest.approx(1, rel=1e-5)

    plan = _model(tmp_path, WASHINGTON, projection=None)
    with h5py.File(tmp_path / "Terrain.hdf", "w") as hdf:
        hdf.attrs["Projection"] = _stored(_wkt(WASHINGTON.crs))
    assert function(plan) == pytest.approx(1, rel=1e-5)
    _set(tmp_path / "Terrain.hdf", "/", "Projection", _wkt("EPSG:3857"))
    with pytest.raises(ValueError, match="'WGS 84 / Pseudo-Mercator' .1 m units. says SI"):
        function(plan)


def test_layers_do_not_state_the_projection_of_the_model(tmp_path):
    """Nor does a terrain, if the model has its own. Whether they fit is not checked."""
    for name in ("terrain", "layer"):
        with h5py.File(tmp_path / f"{name}.hdf", "w") as hdf:
            hdf.attrs["Projection"] = np.bytes_(_wkt("EPSG:3857"))
    _rasmap(tmp_path, terrain="terrain.hdf", layer="layer.hdf")
    assert flood_extent(_model(tmp_path, UTM)) == pytest.approx(UTM.feet)

    _rasmap(tmp_path, layer="layer.hdf")
    plan = _model(tmp_path, WASHINGTON, projection=None)
    assert flood_extent(plan) == 1
    assert infiltration_stats(plan, layer_crs="EPSG:3857") == pytest.approx(1)


@pytest.mark.parametrize("function", FUNCTIONS)
def test_a_model_without_a_projection_is_measured_with_a_warning(tmp_path, caplog, function):
    plan = _model(tmp_path, WASHINGTON, projection=None)
    for _ in range(2):
        assert function(plan) == pytest.approx(1)
    warning = "no projection is known, so its areas were not checked for map distortion"
    assert [text.split(": ")[1] for text in caplog.messages if "map distortion" in text] == [warning]


@pytest.mark.parametrize("function, others", [
    (flood_extent, {"cells": 8}), (storage_outflow, {"flow_area_name": "Mesh"}),
])
@pytest.mark.parametrize("perimeter", [None, np.empty((0, 2))], ids=["missing", "empty"])
def test_a_projection_is_checked_at_every_mesh(tmp_path, function, others, perimeter):
    """The perimeter of one mesh does not tell where another lies."""
    plan = _model(tmp_path, WASHINGTON)
    with h5py.File(plan, "a") as hdf:
        for areas in (GEOMETRY, SERIES + "2D Flow Areas/"):
            hdf.copy(areas + "Mesh", hdf[areas], "Second")
        names = np.array([(b"Mesh", 4), (b"Second", 4)], hdf[GEOMETRY + "Attributes"].dtype)
        del hdf[GEOMETRY + "Attributes"]
        hdf[GEOMETRY + "Attributes"] = names
    assert function(plan, **others) == pytest.approx(1)

    with h5py.File(plan, "a") as hdf:
        del hdf[GEOMETRY + "Second/Perimeter"]
        if perimeter is not None:
            hdf[GEOMETRY + "Second/Perimeter"] = perimeter
    with pytest.raises(ValueError, match="has a projection, but lacks a mesh perimeter"):
        function(plan, **others)

    for path in (plan, tmp_path / "Model.g01.hdf"):
        with h5py.File(path, "a") as hdf:
            del hdf.attrs["Projection"]
    assert function(plan, **others) == pytest.approx(1)


def test_a_projection_is_not_skipped_when_pyproj_is_missing(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "pyproj", None)
    with pytest.raises(OptionalDependencyError, match="requires the 'pyproj' package"):
        flood_extent(_model(tmp_path, UTM, projection='PROJCS["any"]'))

    assert flood_extent(_model(tmp_path, UTM, projection=None, flag=None)) == pytest.approx(UTM.feet)


# --------------------------------------------------------------------------
# Files of another project
# --------------------------------------------------------------------------


@pytest.fixture(params=["active", "passed"])
def load(request, monkeypatch):
    """Load the project in a folder: as the active one, or to be passed as ``ras_object``."""

    def loaded(folder, units):
        (folder / "Model.prj").write_text(
            f"Proj Title=Model\n{units}\nGeom File=g01\nPlan File=p01\nPlan File=p02\n"
        )
        (folder / "Model.g01").write_text("Geom Title=Model\n")
        for plan in ("p01", "p02"):
            (folder / f"Model.{plan}").write_text("Plan Title=Model\nGeom File=g01\n")
        project = init_ras_project(
            folder, "6.6", ras_object=RasPrj(), load_results_summary=False, hide_intro=True
        )
        if request.param == "passed":
            return {"ras_object": project}
        for name, value in vars(project).items():
            monkeypatch.setattr(ras, name, value, raising=False)
        return {}

    return loaded


@pytest.fixture
def folders(tmp_path):
    """Two projects of the same name, both with a plan 01 and a geometry 01."""
    pair = tmp_path / "one", tmp_path / "other"
    for folder in pair:
        folder.mkdir()
    return pair


@pytest.mark.parametrize("function", FUNCTIONS)
@pytest.mark.parametrize("site, units", [(UTM, "SI Units"), (WASHINGTON, "English Units")])
def test_a_plan_of_the_loaded_project_can_be_given_by_number(tmp_path, load, function, site, units):
    plan = _model(tmp_path, site, projection=None)
    project = load(tmp_path, units)
    if function is not storage_outflow:  # which takes only paths
        def number(of, _path, **others):
            return of("01", **others)
        assert function(plan, number, **project) == pytest.approx(site.feet)
    assert function(plan, **project) == pytest.approx(site.feet)


@pytest.mark.parametrize("function", FUNCTIONS)
def test_units_never_come_from_another_project(folders, load, function):
    """The other model is at the same place, as Modified Puls takes the faces of its mesh."""
    one, other = folders
    _model(other, WASHINGTON, projection=None, root="SI Units")
    project = load(other, "SI Units")
    (one / "Other.prj").write_text("Proj Title=Other\nSI Units\n")
    (one / "utm.prj").write_text(_wkt(UTM.crs))
    _rasmap(one, "utm.prj", project="Other")

    assert function(_model(one, WASHINGTON, projection=None), **project) == pytest.approx(1)
    with pytest.raises(ValueError, match="none of its files states it"):
        function(_model(one, WASHINGTON, **NOTHING), **project)


def test_the_geometry_of_a_loaded_project_must_be_in_the_unit_of_the_plan(folders, load):
    """Whether it is the right geometry is not checked."""
    one, other = folders
    plan = _model(one, WASHINGTON, projection=None)
    with h5py.File(plan, "a") as hdf:
        del hdf["Geometry"], hdf[PLAN].attrs["Geometry Filename"]
    (one / "Model.g01.hdf").unlink()
    _model(other, WASHINGTON, projection=None)
    assert flood_extent(plan, **load(other, "English Units")) == 1

    _model(other, WASHINGTON, projection=None, root="SI Units")
    with pytest.raises(ValueError, match="Model.g01.hdf is not in the length unit of .*Model.p01.hdf"):
        flood_extent(plan, **load(other, "SI Units"))

    _model(other, WASHINGTON, projection=None, root=None)
    with pytest.raises(ValueError, match="unit system of Model.g01.hdf cannot be established"):
        flood_extent(plan, **load(other, ""))  # the plan does not speak for it
