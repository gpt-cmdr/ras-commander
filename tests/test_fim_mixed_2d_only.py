"""Opt-in 2D-only admission of mixed 1D/2D models; the default gate stays closed."""
import inspect

import h5py
import numpy as np
import pytest

from ras_commander.fim import FimUnsupportedError, RasFim, _catalog

GEOMETRY = {
    'mesh': ('Geometry/2D Flow Areas/surface/Cells Center Coordinate', {'shape': (2, 2), 'dtype': 'f8'}),
    'xs': ('Geometry/Cross Sections/Attributes', {'shape': (3,), 'dtype': [('RS', 'S16')]}),
    'rivers': ('Geometry/River Centerlines/Attributes', {'shape': (1,), 'dtype': [('Reach', 'S16')]}),
    'storage': ('Geometry/Storage Areas/Attributes', {'data': np.array([(b'Pool',)], dtype=[('Name', 'S16')])}),
}


def plan(tmp_path, *parts):
    path = tmp_path / 'model.p01.hdf'
    with h5py.File(path, 'w') as source:
        for part in parts:
            name, options = GEOMETRY[part]
            source.create_dataset(name, **options)
    return path


@pytest.mark.parametrize('method', [RasFim.validate_2d_model, RasFim.prepare_sloping_model])
def test_opt_in_is_keyword_only_and_off_by_default(method):
    option = inspect.signature(method).parameters['allow_mixed_2d_only']
    assert option.default is False and option.kind is inspect.Parameter.KEYWORD_ONLY


@pytest.mark.parametrize('parts', [('mesh', 'xs'), ('mesh', 'rivers'), ('mesh', 'xs', 'rivers', 'storage')])
def test_mixed_model_needs_the_opt_in_and_records_it(tmp_path, parts):
    path = plan(tmp_path, *parts)
    for options in ({}, {'allow_mixed_2d_only': False}):
        with pytest.raises(FimUnsupportedError, match='Selecting a 2D mesh does not bypass'):
            RasFim.validate_2d_model(path, **options)
    scope = RasFim.validate_2d_model(path, allow_mixed_2d_only=True)
    assert scope['dimension'] == 'mixed_1d_2d'
    assert scope['mixed_model_mode'] == 'two_d_only' and scope['allow_mixed_2d_only'] is True
    assert scope['mesh_names'] == ['surface']
    assert scope['cross_section_count'] == (3 if 'xs' in parts else 0)
    assert scope['river_centerline_records'] == (1 if 'rivers' in parts else 0)


def test_source_text_reach_also_needs_the_opt_in(tmp_path):
    path = plan(tmp_path, 'mesh')
    geometry = tmp_path / 'model.g01'
    geometry.write_text('River Reach=Main,Reach\n', encoding='utf-8')
    with pytest.raises(FimUnsupportedError, match='2D-only'):
        RasFim.validate_2d_model(path, geom_path=geometry)
    scope = RasFim.validate_2d_model(path, geom_path=geometry, allow_mixed_2d_only=True)
    assert scope['mixed_model_mode'] == 'two_d_only' and scope['text_reaches'] == 1


@pytest.mark.parametrize('parts', [('mesh',), ('mesh', 'storage')])
def test_opt_in_changes_nothing_for_a_2d_model(tmp_path, parts):
    path = plan(tmp_path, *parts)
    default = RasFim.validate_2d_model(path)
    assert RasFim.validate_2d_model(path, allow_mixed_2d_only=True) == default
    assert default['dimension'] == '2D-only' and 'mixed_model_mode' not in default


@pytest.mark.parametrize('parts', [('xs', 'rivers'), ('xs', 'storage'), ('storage',), ()])
def test_opt_in_still_refuses_a_model_without_2d_cells(tmp_path, parts):
    with pytest.raises(FimUnsupportedError, match='2D-only'):
        RasFim.validate_2d_model(plan(tmp_path, *parts), allow_mixed_2d_only=True)


def test_opt_in_still_refuses_malformed_geometry(tmp_path):
    path = plan(tmp_path, 'mesh')
    with h5py.File(path, 'a') as source:
        source.create_dataset('Geometry/Cross Sections/Polyline Points', shape=(4, 2), dtype='f8')
    with pytest.raises(FimUnsupportedError, match='orphaned polyline geometry'):
        RasFim.validate_2d_model(path, allow_mixed_2d_only=True)


@pytest.mark.parametrize('value', [1, 0, 'yes', None])
def test_opt_in_must_be_boolean(tmp_path, value):
    path = plan(tmp_path, 'mesh', 'xs')
    with pytest.raises(TypeError, match='allow_mixed_2d_only'):
        RasFim.validate_2d_model(path, allow_mixed_2d_only=value)
    with pytest.raises(TypeError, match='allow_mixed_2d_only'):
        RasFim.prepare_sloping_model(path, path, allow_mixed_2d_only=value)


def terrain(tmp_path):
    import rasterio

    path = tmp_path / 'terrain.tif'
    with rasterio.open(path, 'w', driver='GTiff', width=8, height=8, count=1, dtype='float32',
                       crs='EPSG:6588', transform=rasterio.transform.from_origin(0, 8, 1, 1), nodata=-9999) as target:
        target.write(np.zeros((1, 8, 8), 'float32'))
    return path


def job(hdf, tif, **options):
    return dict(job_id='a', hdf_path=str(hdf), terrain_path=str(tif), timesteps=[0], bbox=[0, 0, 4, 4], **options)


def test_catalog_jobs_opt_in_one_by_one(tmp_path):
    hdf, tif = plan(tmp_path, 'mesh', 'xs'), terrain(tmp_path)
    opted = job(hdf, tif, allow_mixed_2d_only=True)
    [normal] = _catalog._normalise_jobs([opted])
    assert normal['options']['allow_mixed_2d_only'] is True
    # An admitted job does not admit a later job of the same plan.
    with pytest.raises(FimUnsupportedError, match='2D-only'):
        _catalog._normalise_jobs([opted, dict(job(hdf, tif), job_id='b')])
    with pytest.raises(TypeError, match='allow_mixed_2d_only'):
        _catalog._normalise_jobs([job(hdf, tif, allow_mixed_2d_only=1)])
    with pytest.raises(ValueError, match='Horizontal catalog jobs'):
        _catalog._normalise_jobs([job(hdf, tif, allow_mixed_2d_only=True, interpolation='horizontal')])


def test_catalog_default_options_do_not_name_the_opt_in(tmp_path):
    hdf, tif = plan(tmp_path, 'mesh'), terrain(tmp_path)
    [default] = _catalog._normalise_jobs([job(hdf, tif)])
    [off] = _catalog._normalise_jobs([job(hdf, tif, allow_mixed_2d_only=False)])
    assert 'allow_mixed_2d_only' not in default['options']
    assert off == default


def test_prepared_model_passes_and_records_the_opt_in(tmp_path, monkeypatch):
    import geopandas as gpd
    from shapely.geometry import box

    from ras_commander.fim import _engine, _invalid_cells, _sloping

    hdf, tif, engine = plan(tmp_path, 'mesh', 'xs'), terrain(tmp_path), tmp_path / 'engine'
    engine.write_bytes(b'engine')
    cells = gpd.GeoDataFrame({'mesh_name': ['surface'], 'cell_id': [0]}, geometry=[box(1, 1, 3, 3)], crs=6588)
    staged = []
    monkeypatch.setattr(_engine, 'find_engine', lambda _: engine)
    monkeypatch.setattr(_engine, 'engine_method', lambda _: {'sloping': {}})
    monkeypatch.setattr(_engine, 'source_identity', lambda *a, **k: {'epsg': 6588, 'crs_identity': {}})
    monkeypatch.setattr(_invalid_cells, 'load_cells', lambda *a, **k: (cells, []))
    monkeypatch.setattr(_sloping, '_validate_method', lambda *a: None)
    monkeypatch.setattr(_sloping, 'write_binary_mesh_inputs', lambda *a, **k: staged.append(k) or ([], [], {}))
    monkeypatch.setattr(_sloping, '_stage_profiles', lambda *a, **k: ([], 0, 0))

    with pytest.raises(FimUnsupportedError, match='2D-only'):
        RasFim.prepare_sloping_model(hdf, tif, profiles={'max': 'Max'})
    assert not staged
    with RasFim.prepare_sloping_model(hdf, tif, profiles={'max': 'Max'}, allow_mixed_2d_only=True) as prepared:
        assert staged[0]['allow_mixed_2d_only'] is True
        assert prepared.info['model_scope']['mixed_model_mode'] == 'two_d_only'
        prepared._check_sources()

    (tmp_path / 'pure').mkdir()
    with RasFim.prepare_sloping_model(plan(tmp_path / 'pure', 'mesh'), tif, profiles={'max': 'Max'}) as prepared:
        assert 'allow_mixed_2d_only' not in staged[1]
        assert 'model_scope' not in prepared.info
