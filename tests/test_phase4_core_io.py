"""Phase 4 regression and end-to-end resource limits for saved-file operations."""
from concurrent.futures import ThreadPoolExecutor
import gc
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from threading import Event
import time

import geopandas as gpd
import numpy as np
import pandas as pd
import pytest
import shapely
from shapely.geometry import Point, LineString, box, mapping
from pymapgis import Writer, reader as native, writer

from mapgis_agent import attribute_codec, core, snapshot
from mapgis_agent.attributes import prepare_attribute_schema
from mapgis_agent.comparison import compare_native_files
from mapgis_agent.core import Bridge, BridgeError, clear_native_cache, sha
from mapgis_agent.creation import prepare_creation, prepare_modern_crs_creation
from mapgis_agent.crs_contract import read_crs_sidecar, sidecar_path, validate_declared_crs_compatibility
from mapgis_agent.deletion import prepare_deletion
from mapgis_agent.features import prepare_file_operation
from mapgis_agent.foundation import CACHE_MANAGER, UnifiedCacheManager, file_sha256, safe_scalar
from mapgis_agent.io.fast_codec import decode_native_subset, views
from mapgis_agent.ledger.sqlite_ledger import ensure_ledger_db
from mapgis_agent.snapshot import read_snapshot, snapshot_cache_stats

ROOT = Path(__file__).resolve().parents[1]
TM = {'definition': '+proj=tmerc +lat_0=0 +lon_0=117 +k=1 +x_0=500000 +y_0=0 +datum=WGS84 +units=m +no_defs',
      'axis_order': 'xy'}


def lines(n):
    rows = []
    for i in range(n):
        x, y = 500000 + i % 1000, 2800000 + i // 1000 * 4
        rows.append({'type': 'Feature', 'id': str(i+1),
                     'geometry': {'type': 'LineString', 'coordinates': ((x,y),(x+1,y))},
                     'properties': {'ID': i+1, 'GRADE': i % 97, 'VALUE': (i % 1001 - 500) / 8.}})
    return {'type': 'FeatureCollection', 'features': rows}


def write_points(path, count):
    i = np.arange(count, dtype=np.int64)
    geoms = shapely.points(500000.25 + (i % 1000)*4, 2800000.5 + (i // 1000)*4)
    data = gpd.GeoDataFrame({'ID': i+1, 'GRADE': i % 97, 'VALUE': (i % 1001 - 500)/8.},
                            geometry=geoms, crs=TM['definition'])
    Writer(data, make_valid=False, map_scale=1000).to_file(path)


@pytest.fixture(autouse=True)
def cold():
    clear_native_cache()
    yield
    clear_native_cache()


def test_foundation_clean_interpreter():
    code = """
import sys
sys.path.insert(0, sys.argv[1])
import mapgis_agent.foundation as f
assert f.file_sha is f.file_sha256
print(sorted(set(sys.modules) & set('numpy pandas shapely geopandas pymapgis mcp psutil cv2 scipy rasterio ezdxf openpyxl networkx'.split())))
"""
    result = subprocess.check_output([sys.executable, '-I', '-S', '-B', '-X', 'utf8', '-c',
                                      code, str(ROOT/'src')], text=True).strip()
    assert result == '[]'
    assert safe_scalar(pd.NA) is None and safe_scalar(pd.NaT) is None
    assert safe_scalar(np.float64(np.inf)) is None
    print('foundation heavy imports', result)


def modern(b, kind):
    geometries = {
        'wt': [Point(118+i, 25+i) for i in range(3)],
        'wl': [LineString([(118+i, 25), (119+i, 26)]) for i in range(3)],
        'wp': [box(118+i, 25, 119+i, 26) for i in range(3)],
    }[kind]
    features = {'type': 'FeatureCollection', 'features': [
        {'type': 'Feature', 'id': str(i), 'geometry': mapping(g),
         'properties': {'ID': 9, 'NAME': '地层样本' + str(i), 'GRADE': i*1.25}}
        for i, g in enumerate(geometries)]}
    template = {'name': 'layer.' + kind, 'map_scale': 1000,
                'crs': {'definition': 'EPSG:4490', 'axis_order': 'xy'}}
    prepare_modern_crs_creation(b, features, template, 'layer')
    assert snapshot_cache_stats()['entries'] == 0
    return Path(b.apply('layer')['output'])


def edit(b, source, op, request):
    digest = file_sha256(source)
    if op == 'delete':
        return prepare_deletion(b, str(source), digest, [2], request)
    return b.prepare(str(source), digest, [2], request, attributes={'NAME': '新值'})


@pytest.mark.parametrize('kind', ['wt', 'wl', 'wp'])
@pytest.mark.parametrize('op', ['patch', 'delete'])
def test_sidecar_atomic_commit_replay_and_undo(tmp_path, monkeypatch, kind, op):
    b = Bridge(tmp_path)
    source = modern(b, kind)
    original = read_snapshot(source)
    prepared = edit(b, source, op, 'edit')
    assert snapshot_cache_stats()['entries'] == 1
    assert prepared['source_sidecar_sha256'] == file_sha256(sidecar_path(source))
    output = Path(prepared['output'])
    rename, observed = os.replace, []

    def publish(staged, target):
        assert Path(target) == output.parent and not output.parent.exists()
        vector = Path(staged)/output.name
        contract, crs = read_crs_sidecar(vector)
        assert contract['file_sha256'] == file_sha256(vector) == prepared['candidate_sha256']
        assert crs.to_epsg() == 4490
        observed.append(vector.name)
        rename(staged, target)

    with monkeypatch.context() as m:
        m.setattr(os, 'replace', publish)
        b.apply('edit')
    assert observed == [source.name] and snapshot_cache_stats()['warm_inserts'] == 1
    snap = read_snapshot(output)
    assert snap.effective_crs.to_epsg() == 4490
    assert snap.crs_contract == original.crs_contract | {'file_sha256': file_sha256(output)}
    assert b.apply('edit')['reconciled_existing_output']
    if op == 'delete':
        assert snap.ids == (1, 3)
        if kind == 'wp':
            comparison = compare_native_files(str(source), str(output))
            changes = comparison['metadata_changes']
            assert comparison['header_metadata']['before']['header_region_count'] == 3
            assert comparison['header_metadata']['after']['header_region_count'] == 2
            assert {'header_arc_count', 'header_region_count', 'header_record_count'} <= changes.keys()
    else:
        assert snap.row_attributes(1)['NAME'] == '新值'
    b.recover('edit', str(output), file_sha256(output), 'undo')
    restored = Path(b.apply('undo')['output'])
    assert restored.read_bytes() == source.read_bytes()
    assert read_crs_sidecar(restored)[0] == original.crs_contract
    sidecar_path(output).unlink()
    assert b.status('edit')['state'] == 'OUTPUT_CHANGED'
    with pytest.raises(BridgeError, match='OUTPUT_CONFLICT'):
        b.apply('edit')


@pytest.mark.parametrize('kind', ['wt', 'wl', 'wp'])
@pytest.mark.parametrize('op', ['patch', 'delete'])
def test_sidecar_change_between_prepare_and_apply(tmp_path, kind, op):
    b = Bridge(tmp_path)
    path = modern(b, kind)
    receipt = edit(b, path, op, 'edit')
    meta = sidecar_path(path)
    meta.write_bytes(meta.read_bytes() + b' ')
    with pytest.raises(BridgeError, match='CRS_SIDECAR_STALE'):
        b.apply('edit')
    assert not Path(receipt['output']).parent.exists()


def test_schema_sidecar_and_wp_delete_all(tmp_path):
    b = Bridge(tmp_path)
    source = modern(b, 'wp')
    prepare_attribute_schema(b, str(source), file_sha256(source),
                             [{'source': 'NAME', 'name': 'NAME'}], 'schema')
    result = Path(b.apply('schema')['output'])
    assert read_crs_sidecar(result)[1].to_epsg() == 4490
    prepare_deletion(b, str(result), file_sha256(result), [1, 2, 3], 'all')
    deleted = Path(b.apply('all')['output'])
    assert not read_snapshot(deleted).ids and read_crs_sidecar(deleted)[1].to_epsg() == 4490


def test_wrong_frame_blocked_on_saved_operator_and_true_transform_allowed(tmp_path):
    b = Bridge(tmp_path)
    source = modern(b, 'wt')
    template = {'name': 'out.wt', 'map_scale': 1000,
                'crs': {'definition': 'EPSG:4549', 'axis_order': 'xy', 'crs_delivery_mode': 'dual_sidecar'}}
    with pytest.raises(BridgeError, match='CRS_MISMATCH'):
        prepare_file_operation(b, 'overlay.clip', str(source), file_sha256(source), template,
                               {'mask': mapping(box(117, 24, 123, 30))}, 'wrong')
    with pytest.raises(BridgeError, match='CRS_MISMATCH'):
        validate_declared_crs_compatibility('EPSG:4490', 'EPSG:4549')
    with pytest.raises(BridgeError, match='CRS_MISMATCH'):
        validate_declared_crs_compatibility(None, 'EPSG:4490', (110, 25, 190, 25), allow_unknown=True)
    prepare_file_operation(b, 'projection.transform', str(source), file_sha256(source), template,
                           {'source_crs': {'definition': 'EPSG:4490', 'axis_order': 'xy'}}, 'valid')
    result = read_snapshot(b.apply('valid')['output'])
    assert result.effective_crs.to_epsg() == 4549 and result.bbox[1] > 2_000_000
    doc = json.loads(sidecar_path(source).read_bytes())
    doc['declared_proj4'] = result.crs_contract['declared_proj4']
    sidecar_path(source).write_text(json.dumps(doc), encoding='utf-8')
    with pytest.raises(BridgeError, match='CRS_MISMATCH'):
        read_snapshot(source)


def corrupt_string(path, raw):
    data = bytearray(path.read_bytes())
    start, size = core._section_entries(data)[2]
    _, width, fields = attribute_codec.read_header(io.BytesIO(data), start)
    field = next(f for f in fields if f.name == 'NAME')
    pos = start + native._attribute_record_origin(data[start:start+348], size)[0] + width + field.offset
    assert len(raw) < field.storage
    data[pos:pos+field.storage] = raw.ljust(field.storage, b'\0')
    path.write_bytes(data)
    return pos


@pytest.mark.parametrize('raw', [b'AB\xffCD', '层Q₄尾'.encode('gb18030'), '䃎尾'.encode('gb18030')])
def test_strict_gbk_and_explicit_gb18030(tmp_path, raw):
    path = tmp_path/'attr.wt'
    Writer(gpd.GeoDataFrame({'NAME': ['abcdef012345', 'good']}, geometry=[Point(0, 0), Point(2, 3)])).to_file(path)
    pos = corrupt_string(path, raw)
    with pytest.raises(UnicodeDecodeError) as err:
        raw.decode('gbk')
    msg = f'ATTRIBUTE_ENCODING_ERROR: record=1 field=NAME offset={pos+err.value.start} raw_hex={raw.hex()}'
    for load in (lambda: read_snapshot(path), lambda: attribute_codec.Reader(path),
                 lambda: decode_native_subset(path, [0])):
        with pytest.raises(BridgeError, match=msg):
            load()
    assert decode_native_subset(path, [1]).row_attributes(0)['NAME'] == 'good'
    if b'\xff' not in raw:
        assert attribute_codec.Reader(path, encoding_policy='gb18030').data.NAME[0] == raw.decode('gb18030')
        assert read_snapshot(path, encoding_policy='gb18030').row_attributes(0)['NAME'] == raw.decode('gb18030')
        with pytest.raises(BridgeError, match=msg):
            read_snapshot(path)
        assert decode_native_subset(path, [0], encoding_policy='gb18030').row_attributes(0)['NAME'] == raw.decode('gb18030')
    corrupt_string(path, b'AB\0\xffCD')
    assert read_snapshot(path).row_attributes(0)['NAME'] == 'AB'


@pytest.mark.parametrize('kind', ['wt', 'wl', 'wp'])
def test_subset_dense_and_physical_after_deletion(tmp_path, monkeypatch, kind):
    b = Bridge(tmp_path)
    source = modern(b, kind)
    edit(b, source, 'delete', 'del')
    path = Path(b.apply('del')['output'])
    full = read_snapshot(path)
    builds = []
    build = native._PolygonTopologyBuilder.build

    def track(builder, pid):
        builds.append(pid)
        return build(builder, pid)

    monkeypatch.setattr(native._PolygonTopologyBuilder, 'build', track)
    sparse = decode_native_subset(path, [1], expected_sha256=full.blob_sha256)
    assert builds == ([3] if kind == 'wp' else [])
    assert sparse.ids == (3,) and sparse.effective_crs.equals(full.effective_crs)
    for subset in (sparse, decode_native_subset(full.blob, [3], physical_ids=True)):
        assert subset.row_attributes(0) == full.row_attributes(1)
        assert subset.row_style(0) == full.row_style(1)
        assert subset.row_wkb(0) == full.row_wkb(1)
        pd.testing.assert_frame_equal(subset._reader.data, full._reader.data.iloc[[1]], check_exact=True)
    assert decode_native_subset(path, [1, 0]).ids == (3, 1)
    assert decode_native_subset(path, []).ids == ()
    with pytest.raises(BridgeError, match='RECORD_IDS'):
        decode_native_subset(path, [2], physical_ids=True)


def test_database_replaced_and_inline_recovery(tmp_path):
    b = Bridge(tmp_path)
    old = b.db_path.stat()
    replacement = b.db_path.with_suffix('.new')
    with sqlite3.connect(replacement) as db:
        db.execute('CREATE TABLE other(value INTEGER)')
    db.close()
    os.replace(replacement, b.db_path)
    b = Bridge(tmp_path)
    assert ensure_ledger_db(b.db_path) == b.db_path
    now = b.db_path.stat()
    assert (str(b.db_path), now.st_dev, now.st_ino) in core._initialized_databases
    assert old.st_ino != now.st_ino
    source = b.root/'work/a.wt'
    write_points(source, 100)
    before, after, changes = b._build_patch(source, file_sha256(source), [1], {'ID': 98}, {})
    output = b.root/'deliverables/legacy/file.wt'
    receipt = dict(id='old', kind='PATCH', source=str(source), output=str(output), changes=changes)
    with b.connect() as db:
        assert db.execute('SELECT * FROM other').fetchall() == []
        db.execute('INSERT INTO commands VALUES (?,?,?,?,?,?,?,?)',
                   ('old', 'h', 'PREPARED', str(source), before, after, json.dumps(changes), json.dumps(receipt)))
    assert b.apply('old')['state'] == 'APPLIED' and output.read_bytes() == after
    b.recover('old', str(output), sha(after), 'undo')
    assert Path(b.apply('undo')['output']).read_bytes() == before
    # Emulate a historical native structural command with no field journal.
    with b.connect() as db:
        db.execute('INSERT INTO commands VALUES (?,?,?,?,?,?,?,?)',
                   ('native', 'h', 'APPLIED', str(source), before, after, '[]', '{"kind":"NATIVE"}'))
    result = b.recover('native', str(output), sha(after), 'structural')
    assert result['changes'][0]['before'] == 'CAS:' + sha(after)
    assert len(json.dumps(result['changes'])) < 512
    restored = Path(b.apply('structural')['output'])
    assert restored.read_bytes() == before
    b.recover('structural', str(restored), sha(before), 'redo')
    assert Path(b.apply('redo')['output']).read_bytes() == after


def test_cas_wal_15_consecutive_edits(tmp_path):
    b = Bridge(tmp_path)
    source = b.root/'work/base.wt'
    write_points(source, 35_900)
    data = source.read_bytes()
    assert 0 <= 5*1024**2 - len(data) < 146
    source.write_bytes(data.ljust(5*1024**2, b'\0'))
    wal = Path(str(b.db_path) + '-wal')
    peak = 0
    with b.connect() as reader:
        # Pin a real read transaction throughout to prevent close/checkpoint
        # from hiding the high-water mark between prepare and publish.
        reader.execute('BEGIN')
        reader.execute('SELECT count(*) FROM commands').fetchone()
        for i in range(15):
            req = f'edit-{i}'
            preview = b.prepare(str(source), file_sha256(source), [1], req, attributes={'ID': 101+i})
            peak = max(peak, wal.stat().st_size)
            result = b.apply(req, expected_epoch=0)
            source = Path(result['output'])
            assert source.stat().st_size == 5*1024**2
            assert file_sha256(source) == preview['candidate_sha256']
            peak = max(peak, wal.stat().st_size)
    assert 0 < peak <= 20*1024**2
    with b.connect() as db:
        rows = db.execute('SELECT before_blob,after_blob FROM commands ORDER BY rowid').fetchall()
        assert len(rows) == 15 and all(len(col) == 68 and col.startswith(b'CAS:') for r in rows for col in r)
        assert all(a[1] == z[0] for a, z in zip(rows, rows[1:]))
        assert b._read_command_blobs(rows[-1])[1] == source.read_bytes()
    assert b.verify_output('edit-14', str(source))['matches_candidate_records']
    assert len(list((b.root/'work/objects').glob('*/*'))) == 16
    print(f'WAL_PEAK {peak} bytes {peak / 1024**2:.6f} MiB')


@pytest.mark.parametrize('race', ['epoch', 'cancel', 'edit'])
def test_unlocked_staging_revalidates_under_publication_fence(tmp_path, monkeypatch, race):
    b = Bridge(tmp_path)
    path = modern(b, 'wt')
    receipt = edit(b, path, 'patch', 'publish')
    original = b._parse_candidate

    def pause(blob, staged):
        # These writers would deadlock or time out if parsing held BEGIN IMMEDIATE.
        if race == 'epoch':
            assert b.advance_epoch() == 1
        elif race == 'cancel':
            b.cancel('publish')
        else:
            path.write_bytes(blob)
        return original(blob, staged)

    monkeypatch.setattr(b, '_parse_candidate', pause)
    code = {'epoch': 'STALE_PUBLISHER_EPOCH', 'cancel': 'cancelled', 'edit': 'STALE_SOURCE'}[race]
    with pytest.raises(BridgeError, match=code):
        b.apply('publish', expected_epoch=0)
    assert not Path(receipt['output']).parent.exists()


def test_no_stale_cache_backfill_or_candidate_residue(tmp_path, monkeypatch):
    path = tmp_path/'cold.wt'
    write_points(path, 6)
    baseline = snapshot_cache_stats()
    assert len(read_snapshot(path, cache=False).ids) == 6
    assert snapshot_cache_stats() == baseline
    entered, release = Event(), Event()
    original = snapshot.AttributeReader

    def pause(*args, **kwargs):
        entered.set()
        assert release.wait(8)
        return original(*args, **kwargs)

    monkeypatch.setattr(snapshot, 'AttributeReader', pause)
    with ThreadPoolExecutor(max_workers=1) as pool:
        result = pool.submit(read_snapshot, path)
        assert entered.wait(8)
        old = CACHE_MANAGER.generation()
        clear_native_cache()
        assert CACHE_MANAGER.generation() == old+1
        release.set()
        assert result.result().ids == tuple(range(1, 7))
    assert snapshot_cache_stats() == baseline


def test_cache_manager_budget():
    manager = UnifiedCacheManager()
    costs = {'a': 21, 'b': 20, 'c': 19}
    evicted = []

    def register(key):
        def evict(n):
            costs[key] -= n
            evicted.append((key, n))

        manager.register(key, clear_fn=lambda: costs.update({key: 0}),
                         stats_fn=lambda: dict(bytes=costs[key], entries=int(costs[key] > 0)), evict_fn=evict)
    for key in costs:
        register(key)
    manager.touch('a')
    assert manager.enforce_global_budget(32) == 28
    assert evicted == [('b', 20), ('c', 8)]
    assert manager.stats()['total_bytes'] == 32
    manager.clear_all()
    assert manager.stats()['entries'] == 0 and manager.generation() == 1


def test_wp_uint16_limit_writer_and_creation(tmp_path):
    n = 65_536
    x = 500000 + 4 * (np.arange(n) % 256)
    y = 2800000 + 4 * (np.arange(n) // 256)
    frame = gpd.GeoDataFrame({'ID': np.arange(n)}, geometry=shapely.box(x, y, x+2, y+2),
                             crs=TM['definition'])
    message = r'NATIVE_NODE_LIMIT_EXCEEDED: WP unique nodes \(65536\).*65535'
    with pytest.raises(ValueError, match=message):
        Writer(frame, make_valid=False).to_file(tmp_path/'limit.wp')
    assert not (tmp_path/'limit.wp').exists()
    rows = [{'type': 'Feature', 'id': str(i),
             'geometry': {'type': 'Polygon', 'coordinates': (((a,c),(a+2,c),(a+2,c+2),(a,c+2),(a,c)),)}}
            for i, (a, c) in enumerate(zip(x.tolist(), y.tolist()))]
    b = Bridge(tmp_path)
    with pytest.raises(BridgeError, match=message):
        prepare_creation(b, {'type': 'FeatureCollection', 'features': rows},
                         {'name': 'limit.wp', 'map_scale': 1000, 'crs': TM}, 'limit')
    with b.connect() as db:
        assert db.execute('SELECT count(*) FROM commands').fetchone()[0] == 0


def test_wl_creation_100k_matches_pre_refactor_file(tmp_path):
    b = Bridge(tmp_path)
    data = lines(100_000)
    template = {'name': 'g100000.wl', 'map_scale': 1000, 'crs': TM}
    gc.collect()
    start = time.perf_counter()
    preview = prepare_creation(b, data, template, 'create')
    seconds = time.perf_counter() - start
    print(f'WL_PREPARE {seconds:.6f} s')
    assert seconds <= 60
    assert preview['feature_count'] == 100_000 and preview['geometry_readback'] == 'VERIFIED'
    assert snapshot_cache_stats()['entries'] == 0
    raw = bytearray(Path(b.apply('create')['output']).read_bytes())
    pos = core._section_entries(raw)[5][0]
    raw[pos:pos+8] = bytes(8)
    # The writer released in 3.0.0 produces these same bytes for this fixture.
    assert sha(raw) == 'f5f6209b696775c0dd6b74ce82c9e6605d5b8740a412d173c1d33a66d184e7db'
    assert file_sha256(writer.__file__) == file_sha256(ROOT/'vendor/mapgis2shp/src/pymapgis/writer.py')


@pytest.mark.parametrize('scale', [1000, 25000])
def test_wt_views_and_exact_legacy_readback(tmp_path, scale):
    i = np.arange(501)
    path = tmp_path/'scaled.wt'
    data = gpd.GeoDataFrame({'ID': i+1, 'STR': ['矿层'+str(k) for k in i], 'NUMBER': i*1.125},
                            geometry=shapely.points(500000.25 + i, 2800000.5 - i), crs=TM['definition'])
    Writer(data, make_valid=False, map_scale=scale).to_file(path)
    snap = read_snapshot(path)
    reference = native.Reader(path, make_valid=False, read_graphic_params=True)
    for view in views(snap.blob):
        assert not view.flags.writeable and view.base.obj is snap.blob
    pd.testing.assert_frame_equal(snap._reader.data, reference.data, check_exact=True)
    pd.testing.assert_frame_equal(snap._reader.point_params, reference.point_params, check_exact=True)
    assert shapely.equals_exact(snap.geom_array, reference.geom, tolerance=0).all()
    np.testing.assert_array_equal(snap.bbox, reference.bbox)
    assert snap.fields == tuple(map(tuple, reference.fields))
    assert snap.effective_crs.equals(reference.crs)
    assert snap.ids == tuple(range(1, 502))


def test_wt_cold_500k(tmp_path):
    path = tmp_path/'points.wt'
    write_points(path, 500_000)
    clear_native_cache()
    gc.collect()
    start = time.perf_counter()
    snap = read_snapshot(path)
    ms = (time.perf_counter() - start)*1000
    print(f'WT_COLD {ms:.6f} ms')
    assert ms <= 650
    assert len(snap.ids) == 500_000 and snap.ids[-1] == 500_000
    points, attrs = views(snap.blob)
    assert points.base.obj is attrs.base.obj is snap.blob
    assert not points.flags.writeable and not attrs.flags.writeable
    np.testing.assert_array_equal(shapely.get_x(snap.geom_array), points['x'])
    np.testing.assert_array_equal(shapely.get_y(snap.geom_array), points['y'])
    for key in snap.attr_columns:
        np.testing.assert_array_equal(snap._reader.data[key], attrs[key])
    assert read_snapshot(path) is snap


def test_wt_100k_repeated_reads(tmp_path):
    path = tmp_path/'cache.wt'
    write_points(path, 100_000)
    snap = read_snapshot(path)
    assert snap.estimated_bytes == len(snap.blob) + 100_000*(160+3*24)
    for _ in range(10):
        assert read_snapshot(path) is snap
    stats = snapshot_cache_stats()
    assert stats['hits'] == 10 and stats['misses'] == 1 and stats['entries'] == 1
    print(f"WT_REPEATS {stats['hits']}/10 bytes={stats['bytes']}")


@pytest.mark.parametrize('extended', [False, True])
def test_all_fixed_width_types_and_extended_fallback(tmp_path, extended):
    b = Bridge(tmp_path)
    path = modern(b, 'wt')
    fields = [{'name': 'NAME', 'source': 'NAME'}] + [
        {'name': name, 'type': name, 'default': default}
        for name, default in (('byte', 255), ('short', -1234), ('int', 305419896),
                              ('float', 3.141592), ('double', 1.123456789))]
    if extended:
        fields.extend([{'name': 'date', 'type': 'date', 'default': '2024-02-29'},
                       {'name': 'flag', 'type': 'boolean', 'default': True},
                       {'name': 'time', 'type': 'time', 'default': '12:34:56.123456'}])
    prepare_attribute_schema(b, str(path), file_sha256(path), fields, 'typed')
    saved = Path(b.apply('typed')['output'])
    full = read_snapshot(saved)
    expected = attribute_codec.Reader(saved, make_valid=False, read_graphic_params=True)
    pd.testing.assert_frame_equal(full._reader.data, expected.data, check_exact=True)
    part = decode_native_subset(saved, [2, 0])
    pd.testing.assert_frame_equal(part._reader.data, expected.data.iloc[[2, 0]], check_exact=True)
    assert part.batch_attributes([0, 1]) == full.batch_attributes([2, 0])


def test_concurrent_commit_single_rename_and_verified_cas(tmp_path):
    b = Bridge(tmp_path)
    path = b.root/'work/cas.wt'
    write_points(path, 120)
    edit1 = b.prepare(str(path), file_sha256(path), [1], 'once', attributes={'ID': 777})
    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(b.apply, ['once']*6))
    assert sum(not r['reconciled_existing_output'] for r in results) == 1
    assert file_sha256(edit1['output']) == edit1['candidate_sha256']
    bad = b.prepare(str(path), file_sha256(path), [1], 'bad', attributes={'ID': 778})
    b._store.path_for(bad['candidate_sha256']).write_bytes(b'corrupt')
    with pytest.raises(BridgeError, match='OBJECT_CORRUPT'):
        b.apply('bad')
    assert b.status('bad')['state'] == 'PREPARED' and not Path(bad['output']).exists()


def test_stage_and_warm_outside_write_lock(tmp_path, monkeypatch):
    from mapgis_agent.services import publication
    b = Bridge(tmp_path)
    path = modern(b, 'wt')
    edit(b, path, 'patch', 'edit')
    original = publication.warm_snapshot
    seen = []

    def warm(*args, **kwargs):
        assert b.status('edit')['state'] == 'APPLIED'
        seen.append(b.advance_epoch())
        return original(*args, **kwargs)

    monkeypatch.setattr(publication, 'warm_snapshot', warm)
    b.apply('edit', expected_epoch=0)
    assert seen == [1]


def test_actual_map_plan_copy_patch_preserves_companion(tmp_path):
    from mapgis_agent.map_plan import MapPlanEngine
    b = Bridge(tmp_path)
    source = modern(b, 'wt')
    spec = {
        'plan_id': 'b1-crs', 'crs': 'EPSG:4490', 'unit': 'degree', 'scale': 1000,
        'nodes': [
            {'id': 'copy', 'op': 'work.copy', 'params': {'name': 'again.wt'},
             'inputs': [{'role': 'file', 'source_file': str(source), 'expected_sha256': file_sha256(source)}]},
            {'id': 'patch', 'op': 'file.patch', 'params': {'record_ids': [1], 'attributes': {'NAME': '修改'}},
             'inputs': [{'role': 'layer', 'from_node': 'copy', 'output_key': 'file'}]},
        ],
    }
    plan = MapPlanEngine(tmp_path).apply(spec, expected_epoch=0)
    assert plan['status'] == 'COMPLETE'
    item = plan['completed']['patch']
    path = Path(item['paths']['file'])
    assert item['outputs']['file']['sidecar']['sha256'] == file_sha256(sidecar_path(path))
    assert read_crs_sidecar(path)[1].to_epsg() == 4490
    assert read_snapshot(path).row_attributes(0)['NAME'] == '修改'
