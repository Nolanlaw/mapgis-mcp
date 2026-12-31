"""Wave 2 Cluster C. Exercise saved files and the public DBS and DRC entry points."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import struct
import sys
from time import perf_counter
from unittest.mock import patch

import geopandas as gpd
import numpy as np
from pyproj import CRS, Transformer
import pytest
import shapely
from shapely.geometry import LineString, Point, Polygon, box

from mapgis_agent import creation, dbs_multisheet as dbs, drc, spatial_index, topology
from mapgis_agent.foundation import BridgeError, CACHE_MANAGER, file_sha256, sha
from mapgis_agent.io import fast_codec
from mapgis_agent.io.crs_sidecar import write_crs_sidecar
from mapgis_agent.map_sheets import map_sheets
from mapgis_agent.snapshot import clear_native_cache, read_native, read_snapshot
from mapgis_agent.spatial_index import TwoLevelSpatialIndex


def _save(path, geometry, **columns):
    table = gpd.GeoDataFrame(columns, geometry=geometry)
    kind = creation.TYPES[path.suffix]
    creation._encode_native(path, table, 50000, kind, geometry, None, True, [None] * len(table), [])
    write_crs_sidecar(path, CRS.from_epsg(4549))
    return {'file': str(path), 'expected_sha256': file_sha256(path)}


def _atlas(root, *, sheets=2, rows=2, columns=5):
    """Real WT, WL and WP files with disjoint 20 x 18 m units and varying styles."""
    points = [(119.125 + i * .25, 26.08) for i in range(sheets)]
    codes = map_sheets('index', {'points': points, 'scale': 50000},
                       {'definition': 'EPSG:4490', 'axis_order': 'xy'})['sheets']
    project = Transformer.from_crs(4490, 4549, always_xy=True)
    north = round(project.transform(*points[0])[1])
    east = [round(project.transform(*pt)[0]) - columns * 15 for pt in points]
    index = np.arange(rows * columns)
    specs = []
    for i, (code, base) in enumerate(zip(codes, east, strict=True)):
        x, y = base + index % columns * 30, north + index // columns * 30
        polygons = shapely.box(x, y, x + 20, y + 18)
        layers = {
            'wp': _save(root / f'sheet{i}.wp', polygons, ID=index + 700 + i * len(index),
                        AREA=np.full(len(index), 360.), Perimeter=np.full(len(index), 76.),
                        fill_color=index % 67 + 1),
            'wt': _save(root / f'sheet{i}.wt', [Point(base + 2, north + 1), Point(base + 2, north + 31)],
                        ID=[51, 52], color=[8, 9]),
            'wl': _save(root / f'sheet{i}.wl', [LineString([(base, north), (base + 20, north)])],
                        ID=[62], MPLENGTH=[20.]),
        }
        specs.append({'sheet_id': code['code'], 'layers': layers})
    return specs, east, north


@pytest.fixture
def library(tmp_path):
    specs, east, north = _atlas(tmp_path)
    report = dbs.build_multisheet_library(tmp_path, 'atlas', specs)
    return report, specs, east, north


def _equal_exports(left, right):
    for key in ('record_counts', 'lineage', 'source_row_indices'):
        assert left[key] == right[key]
    for kind in left['lineage']:
        first, second = (read_snapshot(Path(result['output_dir']) / f'window.{kind}')
                         for result in (left, right))
        assert first.ids == second.ids
        assert first.wkb_tuple == second.wkb_tuple
        assert first.attr_columns_data == second.attr_columns_data
        assert first.batch_styles(range(len(first.ids))) == second.batch_styles(range(len(second.ids)))
        assert first.blob == second.blob


@pytest.mark.parametrize('damage', ['delete', 'full_bounds', 'local_bounds', 'row', 'record_id', 'sheet'])
def test_single_rtree_edit_rejects_index_and_recovers_all_features(tmp_path, library, damage):
    info, _, x, y = library
    path = Path(info['spatial_index'])
    bounds = [x[0], y, x[0]+12, y+17]
    original = dbs.export_multisheet_window(tmp_path, 'atlas', bounds, 'work/original')
    assert original['record_counts'] == {'wt': 1, 'wl': 1, 'wp': 1}
    with closing(sqlite3.connect(path)) as sql:
        meta = dict(sql.execute('SELECT * FROM meta'))
        assert int(meta['total_feature_count']) == 26
        assert len(bytes.fromhex(meta['feature_content_sha256'])) == 32
        assert json.loads(meta['per_sheet_kind_counts']) == {
            f'{i}:{code}': n for i in range(2) for code, n in enumerate([2, 1, 10])}
        assert json.loads(meta['feature_checksums']) == list(sql.execute(
            'SELECT count(*),sum(id),sum(row_idx) FROM feature_rtree').fetchone())
        with sql:
            changed = sql.execute({
                'delete': 'DELETE FROM feature_rtree WHERE id=1',
                'full_bounds': 'UPDATE feature_rtree SET full_minx=900000 WHERE id=1',
                'local_bounds': 'UPDATE feature_rtree SET minX=900000,maxX=900001 WHERE id=1',
                'row': 'UPDATE feature_rtree SET row_idx=1 WHERE id=1',
                'record_id': 'UPDATE feature_rtree SET record_id=42 WHERE id=1',
                'sheet': 'DELETE FROM sheet_rtree WHERE id=0',
            }[damage])
            assert changed.rowcount == 1
        assert sql.execute('PRAGMA integrity_check').fetchone() == ('ok',)
        assert sql.execute("SELECT rtreecheck('feature_rtree')").fetchone() == ('ok',)
    with TwoLevelSpatialIndex.open(path) as index:
        assert not index.verify_ledger('atlas', info['index_sha256'])
    clear_native_cache()
    with patch.object(dbs, '_read_layer', wraps=dbs._read_layer) as calls:
        recovered = dbs.export_multisheet_window(tmp_path, 'atlas', bounds, 'work/recovered')
    assert len(calls.call_args_list) == 6 and all(not c.kwargs for c in calls.call_args_list)
    _equal_exports(original, recovered)


def test_read_only_connection_survives_different_digest_publication(tmp_path, library):
    info, specs, x, y = library
    path = Path(info['spatial_index'])
    # Seed an unrelated, older companion without changing the immutable JSON ledger.
    old = sha(b'previous ledger')
    data = [{'sheet_id': 'prior', 'layers': {'wt': {
        **specs[0]['layers']['wt'], 'geometries': [Point(1, 2)], 'record_ids': [77]}}}]
    TwoLevelSpatialIndex.build(path, 'atlas', old, data)
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as held:
        assert held.execute('SELECT record_id FROM feature_rtree').fetchone() == (77,)
        updated = dbs.build_multisheet_library(tmp_path, 'atlas', specs)
        assert held.execute('SELECT record_id FROM feature_rtree').fetchone() == (77,)
        with TwoLevelSpatialIndex.open(path) as latest:
            assert latest.verify_ledger('atlas', info['index_sha256'])
            assert not latest.verify_ledger('atlas', old)
            assert latest.path == Path(updated['spatial_index'])
            if sys.platform == 'win32':
                assert path.with_suffix('.ptr').is_file()
                assert latest.path != path
        result = dbs.export_multisheet_window(tmp_path, 'atlas', [x[0], y, x[0]+12, y+17], 'work/new')
        assert result['record_counts']['wp'] == 1


def test_sparse_cold_window_300000_polygons(tmp_path):
    specs, x, y = _atlas(tmp_path, sheets=6, rows=200, columns=250)
    info = dbs.build_multisheet_library(tmp_path, 'large', specs)
    path = Path(info['spatial_index'])
    with closing(sqlite3.connect(path)) as sql:
        assert sql.execute('SELECT count(*) FROM feature_rtree WHERE kind_code=2').fetchone() == (300000,)
    # Trim two metres off every selected polygon, including interior sheets.
    window = [x[0]-1, y+3002, x[-1]+7500, y+3046]
    clear_native_cache()
    assert CACHE_MANAGER.stats()['entries'] == 0
    start = perf_counter()
    indexed = dbs.export_multisheet_window(tmp_path, 'large', window, 'deliverables/indexed')
    elapsed = (perf_counter() - start) * 1000
    assert not indexed['reconciled']
    assert indexed['record_counts'] == {'wt': 0, 'wl': 0, 'wp': 3000}
    assert indexed['source_row_indices']['wp'] == list(range(25000, 25500)) * 6
    expected = [(s['sheet_id'], i+1) for s in specs for i in range(25000, 25500)]
    assert [(r['sheet_id'], r['source_record_id']) for r in indexed['lineage']['wp']] == expected
    result = read_snapshot(tmp_path/'deliverables/indexed/window.wp')
    assert np.all(shapely.area(result.geom_array) == 320.)
    assert np.all(shapely.length(result.geom_array) == 72.)
    assert result.attr_columns_data['AREA'] == (320.,) * 3000
    assert result.attr_columns_data['Perimeter'] == (72.,) * 3000
    assert result.attr_columns_data['ID'] == tuple(
        700 + sheet * 50000 + i for sheet in range(6) for i in range(25000, 25500))
    assert [result.row_style(i)['fill_color'] for i in range(3000)] == [
        i % 67 + 1 for i in range(25000, 25500)] * 6
    # Remove only the synthetic companion from discovery. Decode all 300k
    # source polygons independently and compare complete native output bytes.
    path.rename(path.with_suffix('.offline'))
    clear_native_cache()
    start = perf_counter()
    scan = dbs.export_multisheet_window(tmp_path, 'large', window, 'deliverables/full')
    full_ms = (perf_counter() - start) * 1000
    print(f'300000 WP / 3000 selected: cold={elapsed:.2f} ms, full={full_ms:.2f} ms')
    _equal_exports(indexed, scan)
    assert elapsed <= 8000, f'Cold DBS export took {elapsed:.2f} ms'


def test_sparse_and_dense_thresholds_and_slot_lineage(tmp_path, library):
    _, _, x, y = library
    with patch.object(fast_codec, 'decode_native_subset', wraps=fast_codec.decode_native_subset) as decode:
        sparse = dbs.export_multisheet_window(tmp_path, 'atlas', [x[0], y+30, x[0]+13, y+46], 'work/sparse')
        assert [list(call.args[1]) for call in decode.call_args_list] == [[1], [5]]
        assert all(c.kwargs['physical_ids'] is False and c.kwargs['expected_sha256'] for c in decode.call_args_list)
        assert sparse['source_row_indices'] == {'wt': [1], 'wp': [5]}
        assert sparse['lineage']['wp'][0]['source_record_id'] == 6
        decode.reset_mock()
        with patch.object(dbs, '_read_layer', wraps=dbs._read_layer) as layers:
            dense = dbs.export_multisheet_window(tmp_path, 'atlas', [x[0], y, x[0]+150, y+50], 'work/dense')
        decode.assert_not_called()
        assert len(layers.call_args_list) == 3 and all(not c.kwargs for c in layers.call_args_list)
        assert dense['record_counts'] == {'wt': 2, 'wl': 1, 'wp': 10}


def test_exact_75_percent_keeps_physical_ids_across_deleted_slots(tmp_path):
    specs, x, y = _atlas(tmp_path)
    path = tmp_path/'slots.wt'
    _save(path, [Point(x[0]+i, y+1) for i in range(5)], ID=[60, 61, 62, 63, 64], color=[1, 2, 3, 4, 5])
    blob, _, sections = read_native(path)
    raw = bytearray(blob)
    table = topology._attribute_table(blob, sections, 2)
    raw[sections[0][0] + 2*93] = 0
    raw[table['data'] + 2*table['width']] = 0
    struct.pack_into('<I', raw, 260, 4)
    path.write_bytes(raw)
    write_crs_sidecar(path, CRS.from_epsg(4549))
    specs[0]['layers']['wt'] = {'file': str(path), 'expected_sha256': sha(raw)}
    built = dbs.build_multisheet_library(tmp_path, 'slots', specs)
    bounds = [x[0]+1, y, x[0]+6, y+4]
    with patch.object(fast_codec, 'decode_native_subset', wraps=fast_codec.decode_native_subset) as decode:
        result = dbs.export_multisheet_window(tmp_path, 'slots', bounds, 'work/selected')
    assert any(c.args == (path, [1, 2, 3]) for c in decode.call_args_list)
    assert result['source_row_indices']['wt'] == [1, 2, 3]
    assert [r['source_record_id'] for r in result['lineage']['wt']] == [3, 4, 5]
    assert read_snapshot(tmp_path/'work/selected/window.wt').attr_columns_data['ID'] == (62, 63, 64)
    Path(built['spatial_index']).rename(tmp_path/'offline.sqlite3')
    _equal_exports(result, dbs.export_multisheet_window(tmp_path, 'slots', bounds, 'work/scanned'))


def test_wp_wl_derived_attributes_and_drc_stale_area(tmp_path, library):
    _, _, x, y = library
    bounds = [x[0], y, x[0]+12, y+17]
    dbs.export_multisheet_window(tmp_path, 'atlas', bounds, 'work/clip')
    wp = tmp_path / 'work/clip/window.wp'
    wl = read_snapshot(tmp_path / 'work/clip/window.wl')
    assert wl.attr_columns_data['MPLENGTH'] == (12.,)
    snap = read_snapshot(wp)
    assert snap.geometries[0].area == 204 and snap.geometries[0].length == 58
    for field, value in [('AREA', 204.), ('面积', 204.), ('Perimeter', 58.), ('周长', 58.)]:
        assert abs(snap.attr_columns_data[field][0] - value) < 1e-6
    assert drc.run_drc_audit([wp])['summary']['passed']
    raw = bytearray(snap.blob)
    table = topology._attribute_table(raw, snap.sections, 9)
    area = next(field for field in table['fields'] if field.name == 'AREA')
    struct.pack_into('<d', raw, table['data'] + table['width'] + area.offset, 360.)
    stale = tmp_path / 'stale.wp'
    stale.write_bytes(raw)
    report = drc.run_drc_audit([stale])
    finding, = report['violations']
    assert finding['rule_id'] == 'DRC_DERIVED_ATTRIBUTE_STALE'
    assert finding['stored_value'] == 360 and finding['geometry_value'] == 204
    assert finding['severity'] == 'ERROR' and not report['summary']['passed']


def test_derived_tolerance_placeholders_and_incremental_equivalence(tmp_path):
    original, edited = tmp_path/'base.wp', tmp_path/'edited.wp'
    geoms = [box(i*20, 0, i*20+10, 10) for i in range(6)]
    for target, length in ((original, 40.), (edited, 41.)):
        _save(target, geoms, MPAREA=[0., 100., 102., 98., 100., 100.], shape_len=[40.]*5 + [length])
    assert drc.run_drc_audit([original])['summary']['passed']
    report = drc.run_drc_audit([edited], before_files=[original])
    assert report == drc.run_drc_audit_incremental([edited], before_files=[original])
    finding, = report['violations']
    assert finding['field'] == 'shape_len' and finding['record_ids'] == [6]


@pytest.mark.parametrize('fault', ['missing', 'reverse'])
def test_shared_hole_signed_walk_is_a_hard_error(tmp_path, fault):
    valid = tmp_path / 'donut.wp'
    hole = box(5, 5, 15, 15)
    _save(valid, [box(-20, 0, -10, 10), Polygon(box(0, 0, 20, 20).exterior, [hole.exterior]), hole])
    assert topology.validate_wp_topology(valid)['shared_arcs'] == 1
    assert drc.run_drc_audit([valid])['summary']['passed']
    blob, _, sections = read_native(valid)
    raw = bytearray(blob)
    count, off = struct.unpack_from('<2i', raw, sections[8][0]+2*40+1)
    pos = sections[1][0] + off + 4*(count-1)
    arc, = struct.unpack_from('<i', raw, pos)
    assert abs(arc) == 3
    struct.pack_into('<i', raw, pos, 9999 if fault == 'missing' else -arc)
    bad = tmp_path / 'bad.wp'
    bad.write_bytes(raw)
    write_crs_sidecar(bad, CRS.from_epsg(4549))
    reason = 'invalid arc 9999' if fault == 'missing' else 'directed ring'
    with pytest.raises(BridgeError, match=reason):
        topology.validate_wp_topology(bad)
    report = drc.run_drc_audit([bad], before_files=[valid])
    assert report == drc.run_drc_audit_incremental([bad], before_files=[valid])
    finding, = report['violations']
    assert finding['rule_id'] == 'DRC_WP_ARC_TOPOLOGY' and reason in finding['message']
    assert finding['severity'] == 'ERROR' and not report['summary']['passed']


def test_frames_and_annotation_footprint(tmp_path):
    for code in (4549, 4509):
        crs = CRS.from_epsg(code)
        drc.check_frame_values(crs, [500000, 2800000, 500020, 2800050])
        with pytest.raises(BridgeError, match='AUDIT_XY_SWAPPED'):
            drc.check_frame_values(crs, [2800000, 500000, 2800050, 500020])
    for y in (91., -91.):
        with pytest.raises(BridgeError, match='AUDIT_LATITUDE_RANGE'):
            drc.check_frame_values(CRS.from_epsg(4490), [120, y, 121, y])
    from test_drc_lvs import write_layer
    wp = write_layer(tmp_path, 'unit.wp', [box(0, 0, 10, 10)])
    wt = write_layer(tmp_path, 'label.wt', [Point(9, 5)], texts=['第四系地层注记'],
                     style={'height': 2., 'width': 2.})
    report = drc.run_drc_audit([wp], label_files=[wt])
    finding, = report['violations']
    assert finding['rule_id'] == 'DRC_LABEL_BOX_OUTSIDE' and finding['outside_fraction'] > .5
    assert not report['summary']['passed']


def test_lvs_status_color_severity_and_exemptions(tmp_path):
    path = tmp_path/'q.wp'
    _save(path, [box(0, 0, 5, 5)], CODE=['Q'], COLOR_NO=[7])
    assert drc.run_drc_audit([path])['summary']['lvs_status'] == 'SKIPPED_NO_LEGEND'
    items = [{'code': 'Q', 'color_no': 7, 'rgb': [255, 255, 115]}]
    clean = drc.run_drc_audit([path], legend_items=items)
    assert clean['summary']['lvs_status'] == 'EXECUTED' and clean['summary']['passed']
    palette = tmp_path/'legend.json'
    palette.write_text(json.dumps({'legend_items': items, 'palette': {'7': [0, 0, 0]}}), encoding='utf-8')
    report = drc.run_drc_audit([path], slib_path=palette)
    assert report['summary']['lvs_status'] == 'EXECUTED'
    assert report['summary']['severe_color_deviation_count'] == 1 and not report['summary']['passed']
    finding, = report['violations']
    assert finding['rule_id'] == 'LVS_STANDARD_DEVIATION' and finding['severity'] == 'ERROR'
    assert finding['rgb_distance'] > 200 and finding['record_ids'] == [1]
    exempt = drc.run_drc_audit([path], slib_path=palette,
                               exceptions=[{'code': 'Q', 'file': path.name, 'reason': 'project palette'}])
    assert exempt['summary']['passed'] and exempt['summary']['severe_color_deviation_count'] == 0


def test_shared_cache_limits_clear_and_global_eviction(tmp_path):
    clear_native_cache()
    wp, wt = tmp_path/'unit.wp', tmp_path/'anchor.wt'
    _save(wp, [box(0, 0, 5, 5)], CODE=['Q'])
    _save(wt, [Point(1, 1)])
    original = CACHE_MANAGER.global_limit_bytes
    try:
        drc.run_drc_audit([wp], label_files=[wt], legend_items=[{'code': 'Q'}])
        for i in range(35):
            spatial_index.get_layer_strtree(wt, str(i), [Point(i, 0)])
        stats = CACHE_MANAGER.stats()['caches']
        assert stats['drc']['max_bytes'] == 64 * 1024**2
        assert stats['drc']['layers'] == 2 and stats['drc']['labels'] == stats['drc']['legends'] == 1
        assert stats['spatial_index']['max_bytes'] == 48 * 1024**2
        assert stats['spatial_index']['entries'] == 32 and stats['spatial_index']['bytes'] == 32 * 192
        initial = CACHE_MANAGER.stats()['bytes']
        assert CACHE_MANAGER.enforce_global_budget(0) == initial
        assert CACHE_MANAGER.stats()['entries'] == CACHE_MANAGER.stats()['bytes'] == 0
        CACHE_MANAGER.enforce_global_budget(original)
        drc.run_drc_audit([wp])
        spatial_index.get_layer_strtree(wt, 'again', [Point(0, 0)])
        clear_native_cache()
        assert CACHE_MANAGER.stats()['entries'] == 0
    finally:
        CACHE_MANAGER.enforce_global_budget(original)
        clear_native_cache()


def test_clear_during_construction_fences_late_cache_writes(tmp_path):
    from mapgis_agent.audit import wp_graph
    path = tmp_path/'baseline.wp'
    _save(path, [box(0, 0, 5, 5)], CODE=['Q'])
    clear_native_cache()
    tree = spatial_index.STRtree
    audit = drc._audit_layer

    def construct(geoms):
        clear_native_cache()
        return tree(geoms)

    def run(*args):
        clear_native_cache()
        return audit(*args)

    with patch.object(spatial_index, 'STRtree', side_effect=construct):
        assert len(spatial_index.get_layer_strtree(path, 'test', [Point(1, 1)])) == 1
    assert CACHE_MANAGER.stats()['caches']['spatial_index']['entries'] == 0
    with patch.object(drc, '_audit_layer', side_effect=run), patch.object(wp_graph, 'STRtree', wraps=tree) as arcs:
        drc.run_drc_audit([path], legend_items=[{'code': 'Q'}])
        arcs.assert_not_called()
    assert CACHE_MANAGER.stats()['caches']['drc']['entries'] == 0


def test_shared_lru_budget_and_late_wp_arc_index(tmp_path):
    from mapgis_agent.audit import cache, wp_graph
    clear_native_cache()
    try:
        for store in (cache._DRC_LAYER_CACHE, cache._DRC_LABEL_CACHE, cache._DRC_LEGEND_CACHE):
            cache._remember(store, 'same', object(), 24 * 1024**2)
        info = CACHE_MANAGER.stats()['caches']['drc']
        assert info['bytes'] == 48 * 1024**2 and info['layers'] == 0
        assert info['labels'] == info['legends'] == 1
        old, new = tmp_path/'old.wp', tmp_path/'new.wp'
        geoms = [box(i*20, 0, i*20+10, 10) for i in range(20)]
        _save(old, geoms)
        _save(new, [box(0, 0, 11, 10), *geoms[1:]])
        with patch.object(wp_graph, 'STRtree', wraps=wp_graph.STRtree) as tree:
            drc.run_drc_audit([old])
            tree.assert_not_called()
            incremental = drc.run_drc_audit_incremental([new], before_files=[old])
            tree.assert_called_once()
        assert incremental == drc.run_drc_audit([new], before_files=[old])
    finally:
        clear_native_cache()
