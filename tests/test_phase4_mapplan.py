"""Cluster H regressions at the plan, SQLite, CAS and journal boundaries."""
import ast
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from zipfile import ZipFile

import pytest

from mapgis_agent import map_plan
from mapgis_agent.core import Bridge
from mapgis_agent.creation import prepare_modern_crs_creation
from mapgis_agent.crs_contract import read_crs_sidecar, sidecar_path
from mapgis_agent.fdr import export_fdr_bundle
from mapgis_agent.foundation import BridgeError, file_sha256
from mapgis_agent.map_plan import MapPlanEngine
from mapgis_agent.snapshot import read_snapshot


def _read(path):
    return json.loads(Path(path).read_bytes())


def _copies(root):
    path = root / 'input.txt'
    path.write_bytes(b'copy me')
    return {'plan_id': 'new', 'crs': 'LOCAL', 'unit': 'local', 'scale': 1000, 'nodes': [
        {'id': 'one', 'op': 'work.copy', 'inputs': [
            {'role': 'file', 'source_file': str(path), 'expected_sha256': file_sha256(path)}]},
        {'id': 'two', 'op': 'work.copy', 'inputs': [
            {'role': 'file', 'from_node': 'one', 'output_key': 'file'}]},
    ]}


def test_first_publisher_loses_epoch_before_final_checkpoint(tmp_path, monkeypatch):
    engine = MapPlanEngine(tmp_path)
    spec = _copies(tmp_path)
    ledger = tmp_path / 'evidence/commands.sqlite3'
    assert not ledger.exists()
    publish = engine._publish
    folder = engine.directory / 'new'

    def preempt(state, cache, directory, epoch):
        if state['status'] == 'COMPLETE':
            assert epoch == 0
            assert pool.submit(lambda: Bridge(tmp_path).advance_epoch()).result(timeout=10) == 1
        return publish(state, cache, directory, epoch)

    with ThreadPoolExecutor(1) as pool, monkeypatch.context() as patch:
        patch.setattr(engine, '_publish', preempt)
        with pytest.raises(BridgeError, match='STALE_PUBLISHER_EPOCH: active epoch is 1'):
            engine.apply(spec, expected_epoch=0)
    assert _read(folder / 'state.json')['status'] == 'RUNNING'
    assert Bridge(tmp_path).current_epoch() == 1
    with pytest.raises(BridgeError, match='STALE_PUBLISHER_EPOCH'):
        engine.resume('new')
    recovered = engine.resume('new', expected_epoch=1)
    assert recovered['reused_nodes'] == ['one', 'two']
    assert recovered['status'] == 'COMPLETE' and recovered['publisher_epoch'] == 1


def test_first_publication_excludes_other_sqlite_writers_through_replace(tmp_path, monkeypatch):
    engine = MapPlanEngine(tmp_path)
    ledger = tmp_path / 'evidence/commands.sqlite3'
    assert not ledger.exists()
    checkpoint = engine._checkpoint
    observations = []

    def competing_writer():
        # A zero-timeout attempt distinguishes mutual exclusion from a slow thread.
        bridge = Bridge(tmp_path)
        with closing(sqlite3.connect(ledger, timeout=0)) as db:
            assert db.execute('PRAGMA journal_mode').fetchone() == ('wal',)
            assert db.execute('SELECT count(*) FROM commands').fetchone() == (0,)
            try:
                db.execute('BEGIN IMMEDIATE')
            except sqlite3.OperationalError as exc:
                assert exc.sqlite_errorcode == sqlite3.SQLITE_BUSY
                return 'locked'
            db.rollback()
        return bridge.advance_epoch()  # The former missing-DB branch allowed this.

    def probe(state, cache, folder):
        if state['status'] == 'COMPLETE':
            observations.append(pool.submit(competing_writer).result(timeout=10))
        checkpoint(state, cache, folder)
        if state['status'] == 'COMPLETE':
            observations.append(pool.submit(competing_writer).result(timeout=10))

    with ThreadPoolExecutor(1) as pool:
        monkeypatch.setattr(engine, '_checkpoint', probe)
        done = engine.apply(_copies(tmp_path), expected_epoch=0)
        assert observations == ['locked', 'locked']
        assert done['publisher_epoch'] == Bridge(tmp_path).current_epoch() == 0
        assert pool.submit(lambda: Bridge(tmp_path).advance_epoch()).result(timeout=10) == 1


@pytest.mark.parametrize('expected', [False, 0.0, -1, 1])
def test_invalid_first_epoch_initializes_ledger_without_publishing(tmp_path, expected):
    with pytest.raises(BridgeError, match='STALE_PUBLISHER_EPOCH: active epoch is 0'):
        map_plan.apply(_copies(tmp_path), root=tmp_path, expected_epoch=expected)
    assert (tmp_path / 'evidence/commands.sqlite3').is_file()
    assert not (tmp_path / 'work/plans/new/state.json').exists()


@pytest.fixture
def projected_plan(tmp_path):
    bridge = Bridge(tmp_path)
    features = {'type': 'FeatureCollection', 'features': [
        {'type': 'Feature', 'id': '1', 'properties': {'ID': 17, 'code': 'SAMPLE_A'},
         'geometry': {'type': 'Point', 'coordinates': [40_500_100, 2_800_000]}}]}
    template = {'name': 'sample.wt', 'map_scale': 1000,
                'crs': {'definition': 'EPSG:4528', 'axis_order': 'xy'}}
    prepare_modern_crs_creation(bridge, features, template, 'seed')
    source = Path(bridge.apply('seed')['output'])
    assert read_crs_sidecar(source)[1].to_epsg() == 4528
    return {'plan_id': 'projected', 'crs': 'EPSG:4528', 'unit': 'm', 'scale': 1000, 'nodes': [
        {'id': 'copy', 'op': 'work.copy', 'params': {'name': 'copy.wt'},
         'inputs': [{'role': 'file', 'source_file': str(source), 'expected_sha256': file_sha256(source)}]},
        {'id': 'edit', 'op': 'file.patch', 'params': {'record_ids': [1], 'attributes': {'code': 'EDITED'}},
         'inputs': [{'role': 'file', 'from_node': 'copy', 'output_key': 'file'}]},
        {'id': 'audit', 'op': 'drc.audit', 'params': {'reference_crs': 'EPSG:4528'},
         'inputs': [{'role': 'layer', 'from_node': 'edit', 'output_key': 'file'}]},
    ]}


@pytest.mark.parametrize('patch_op', ['file.patch', 'mapgis_prepare_patch'])
def test_patch_cas_and_audit_receive_projected_sidecar(tmp_path, projected_plan, patch_op):
    engine = MapPlanEngine(tmp_path)
    projected_plan['nodes'][1]['op'] = patch_op
    done = engine.apply(projected_plan, expected_epoch=0)
    assert done['status'] == 'COMPLETE'
    copy, edit, audit = (done['completed'][name] for name in ('copy', 'edit', 'audit'))
    assert edit['outputs']['file']['sha256'] != copy['outputs']['file']['sha256']
    receipt = _read(edit['paths']['report'])
    assert receipt['state'] == 'APPLIED'
    report = _read(audit['paths']['report'])
    assert report['summary']['passed'] is True
    [layer] = report['files']
    assert layer['crs']['epsg'] == 4528 and layer['crs']['false_easting'] == 40_500_000
    assert layer['sha256'] == edit['outputs']['file']['sha256']
    meta = edit['outputs']['file']['sidecar']
    assert meta['sha256'] == receipt['sidecar_sha256']
    for path in map(Path, [receipt['output'], edit['paths']['file'], layer['file']]):
        contract, crs = read_crs_sidecar(path)
        assert crs.to_epsg() == 4528 and contract['file_sha256'] == file_sha256(path)
        assert sidecar_path(path).read_bytes() == engine.store.read_bytes(meta['sha256'])
        assert read_snapshot(path).row_attributes(0)['code'] == 'EDITED'
    assert audit['summary'] == {'passed': True, 'error_count': 0, 'violation_count': 0}
    sidecar_path(edit['paths']['file']).unlink()
    hot = engine.apply(projected_plan, expected_epoch=0)
    assert hot['reused_nodes'] == ['copy', 'edit', 'audit']
    assert hot['completed'] == done['completed']
    assert file_sha256(sidecar_path(edit['paths']['file'])) == meta['sha256']


@pytest.mark.parametrize('fault', ['missing', 'rewritten'])
def test_patch_cannot_seal_a_sidecar_that_differs_from_the_receipt(tmp_path, projected_plan, fault):
    engine = MapPlanEngine(tmp_path)

    def race(node, inputs, ctx):
        if node.op == 'file.patch':
            result = engine._execute(node, inputs, ctx)
            path = sidecar_path(result['file'])
            if fault == 'missing':
                path.unlink()
            else:
                path.write_bytes(path.read_bytes() + b'\n')
                assert read_crs_sidecar(result['file'])[1].to_epsg() == 4528
            return result

    with pytest.raises(BridgeError, match='PLAN_OUTPUT_CHANGED'):
        engine.apply(projected_plan, executor=race)
    state = _read(engine.directory / 'projected/state.json')
    assert state['interruption']['node'] == 'edit' and list(state['completed']) == ['copy']


@pytest.mark.parametrize('reference,rule', [('EPSG:4490', 'AUDIT_UNPROJECTED_MIX'),
                                            ('EPSG:4549', 'AUDIT_FALSE_EASTING')])
def test_failed_projection_gate_stops_downstream_and_resume(tmp_path, projected_plan, reference, rule):
    engine = MapPlanEngine(tmp_path)
    projected_plan['nodes'][-1]['params']['reference_crs'] = reference
    projected_plan['nodes'].append({'id': 'after', 'op': 'work.copy', 'inputs': [
        {'role': 'report', 'from_node': 'audit', 'output_key': 'report'}]})
    folder = engine.directory / 'projected'
    with pytest.raises(BridgeError, match='PLAN_AUDIT_FAILED'):
        engine.apply(projected_plan)
    state = _read(folder / 'state.json')
    assert state['status'] == 'INTERRUPTED' and set(state['completed']) == {'copy', 'edit'}
    assert state['interruption']['node'] == 'audit'
    assert state['interruption']['code'] == 'PLAN_AUDIT_FAILED'
    assert state['interruption']['summary'] == {'passed': False, 'error_count': 1, 'violation_count': 1}
    [report] = (folder / 'runs/audit').glob('*/report.json')
    assert _read(report)['violations'][0]['rule_id'] == rule
    assert not (folder / 'runs/after').exists()
    with pytest.raises(BridgeError, match='PLAN_AUDIT_FAILED'):
        engine.resume('projected')
    assert _read(folder / 'state.json')['status'] == 'INTERRUPTED'


@pytest.mark.parametrize('op', ['drc.audit', 'mapgis_audit_check'])
def test_only_explicit_true_allows_failed_audit_and_preserves_total(tmp_path, projected_plan, op):
    engine = MapPlanEngine(tmp_path)
    audit = projected_plan['nodes'][-1]
    audit['op'] = op
    audit['inputs'][0]['role'] = 'files'
    params = audit['params']
    params['legend_items'] = []
    page = {'violation_limit': 0}
    params.update(page if op == 'drc.audit' else {'options': page})
    with pytest.raises(BridgeError, match='PLAN_AUDIT_FAILED'):
        engine.apply(projected_plan)
    params['allow_audit_failure'] = True
    result = engine.apply(projected_plan)
    assert result['status'] == 'COMPLETE'
    entry = result['completed']['audit']
    # The edited code is missing from the legend and outside the reference set.
    assert entry['summary'] == {'passed': False, 'error_count': 1, 'violation_count': 2}
    assert _read(entry['paths']['report'])['violations'] == []
    assert engine.resume('projected')['completed']['audit'] == entry
    params['allow_audit_failure'] = 1
    with pytest.raises(BridgeError, match='PLAN_AUDIT_FAILED'):
        engine.apply(projected_plan)


@pytest.mark.parametrize('action', ['apply', 'resume'])
def test_old_failed_audit_cannot_bypass_gate_from_cache_or_checkpoint(tmp_path, action):
    engine = MapPlanEngine(tmp_path)
    spec = {'plan_id': 'legacy', 'crs': 'LOCAL', 'unit': 'local', 'scale': 1,
            'nodes': [{'op': 'drc.audit', 'id': 'audit'}]}
    ok = {'report': {'summary': {'passed': True, 'error_count': 0}, 'violations': []}}
    engine.apply(spec, executor=lambda *_: ok)
    folder = engine.directory / 'legacy'
    # Recreate an old, digest-valid report sealed before strict gating was introduced.
    obj = engine.store.put_bytes(b'{"summary":{"passed":false,"error_count":1},"violations":[{}]}')
    state = _read(folder / 'state.json')
    entry = state['completed']['audit']
    entry.pop('summary', None)
    entry['outputs']['report'] = {'sha256': obj.digest, 'bytes': obj.size, 'name': 'report.json'}
    Path(entry['paths']['report']).write_bytes(engine.store.read_bytes(obj.digest))
    (folder / 'state.json').write_text(json.dumps(state), encoding='utf8')
    (folder / 'cache_index.json').write_text(json.dumps({entry['cache_key']: entry['outputs']}), encoding='utf8')
    with pytest.raises(BridgeError, match='PLAN_AUDIT_FAILED'):
        if action == 'resume':
            engine.resume('legacy')
        else:
            engine.apply(spec)
    assert _read(folder / 'state.json')['status'] == 'INTERRUPTED'


def test_real_journal_fsync_before_facade_crash_and_replay(tmp_path, monkeypatch):
    engine = MapPlanEngine(tmp_path)
    journal = engine.directory / 'new/journal.jsonl'
    append, fsync = map_plan._append_journal, os.fsync
    synced = []

    class Crash(BaseException):
        pass

    def observe(fd):
        fsync(fd)
        if journal.exists() and os.path.samestat(os.fstat(fd), journal.stat()):
            synced.append(journal.read_bytes())

    def crash(folder, entry):
        append(folder, entry)
        if entry['node_id'] == 'two':
            raise Crash

    with monkeypatch.context() as patch:
        patch.setattr(os, 'fsync', observe)
        patch.setattr(map_plan, '_append_journal', crash)
        with pytest.raises(Crash):
            engine.apply(_copies(tmp_path))
    lines = journal.read_bytes().splitlines(keepends=True)
    assert [json.loads(line)['node_id'] for line in lines] == ['one', 'two']
    assert synced == [lines[0], b''.join(lines)]
    restored = MapPlanEngine(tmp_path).resume('new')
    assert restored['status'] == 'COMPLETE'
    assert restored['reused_nodes'] == ['one', 'two'] and not restored['executed_nodes']
    assert not journal.exists()


def test_abrupt_exit_after_19th_append_recovers_across_checkpoint(tmp_path):
    spec = _copies(tmp_path)
    source = spec['nodes'][0]
    spec['nodes'] = [source | {'id': f'n{i}', 'params': {'name': f'{i}.txt'}} for i in range(1, 21)]
    child = """
import json, os, sys
sys.path.insert(0, sys.argv[1])
from mapgis_agent import map_plan
append = map_plan._append_journal
def crash(folder, entry):
    append(folder, entry)
    if entry['node_id'] == 'n19':
        os._exit(73)
map_plan._append_journal = crash
map_plan.apply(json.load(sys.stdin), root=sys.argv[2], expected_epoch=0, max_workers=4)
"""
    src = Path(map_plan.__file__).parents[1]
    result = subprocess.run([sys.executable, '-s', '-B', '-X', 'utf8', '-c', child, str(src), str(tmp_path)],
                            input=json.dumps(spec), capture_output=True, text=True, encoding='utf8', timeout=45)
    assert result.returncode == 73, result.stderr
    folder = tmp_path / 'work/plans/new'
    assert len(_read(folder / 'state.json')['completed']) == 16
    journal = folder / 'journal.jsonl'
    assert [json.loads(line)['node_id'] for line in journal.read_bytes().splitlines()] == ['n17', 'n18', 'n19']
    restored = map_plan.resume('new', root=tmp_path, expected_epoch=0, max_workers=4)
    assert restored['status'] == 'COMPLETE' and restored['executed_nodes'] == ['n20']
    assert restored['reused_nodes'] == [f'n{i}' for i in range(1, 20)]
    assert not journal.exists()


def test_fdr_selects_ledger_events_and_records_audit_interruption(tmp_path, projected_plan):
    projected_plan['nodes'][-1]['params']['reference_crs'] = 'EPSG:4490'
    with pytest.raises(BridgeError, match='PLAN_AUDIT_FAILED'):
        map_plan.apply(projected_plan, root=tmp_path)
    path = tmp_path / 'evidence.zip'
    bundle = export_fdr_bundle(tmp_path, path, plan_id='projected', request_ids=['seed', 'seed'])
    assert bundle['verified']
    with ZipFile(path) as archive:
        events = [json.loads(line) for line in archive.read('events.jsonl').splitlines()]
        state = json.loads(archive.read('plan_state.json'))
    assert state['status'] == 'INTERRUPTED'
    assert events[-2]['code'] == 'PLAN_AUDIT_FAILED' and events[-2]['summary']['passed'] is False
    assert [row['request_id'] for row in events if row['event'] == 'command_checkpoint'] == ['seed']
    assert events[-1]['state'] == 'APPLIED'


def test_nonfinite_numbers_stay_out_of_cache_keys_reports_and_fdr(tmp_path):
    spec = _copies(tmp_path)
    node = spec['nodes'][0]
    with pytest.raises(ValueError, match='Out of range float'):
        map_plan.compute_cache_key(node | {'params': {'bad': float('nan')}}, [], spec)
    with pytest.raises(ValueError, match='Out of range float'):
        map_plan.apply(spec, root=tmp_path, executor=lambda *_: {'file': {'bad': float('inf')}})
    assert _read(tmp_path / 'work/plans/new/state.json')['completed'] == {}
    archive = tmp_path / 'invalid.zip'
    with pytest.raises(ValueError, match='Out of range float'):
        export_fdr_bundle(tmp_path, archive, drc_report={'bad': float('-inf')})
    assert not archive.exists()


def test_plan_has_no_reverse_imports():
    root = Path(map_plan.__file__).parent
    modules = [root / 'map_plan.py', root / 'fdr.py', *(root / 'plan').rglob('*.py')]
    violations = []
    for file in modules:
        for node in ast.walk(ast.parse(file.read_text(encoding='utf8'))):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                names = [node.module or '', *(alias.name for alias in node.names)]
            else:
                continue
            for name in names:
                if {'server', 'mcp_surface', 'workspace'}.intersection(name.split('.')):
                    violations.append((file.name, node.lineno, name))
    assert not violations
