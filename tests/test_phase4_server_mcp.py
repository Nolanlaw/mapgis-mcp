"""Public MCP contracts and cold-process regression tests for Phase 4."""
from __future__ import annotations

import asyncio
from contextlib import closing
from copy import deepcopy
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
from statistics import median
import subprocess
import sys
from time import perf_counter
from types import SimpleNamespace

from mcp import ClientSession, StdioServerParameters
import mcp.client.stdio as stdio
from mcp.shared.memory import create_connected_server_and_client_session
from mcp.types import ListToolsResult
import psutil
from pydantic_core import to_json
import pytest

from mapgis_agent import server as entry
from mapgis_agent.jobs import JobManager
from mapgis_agent.mcp_surface import _Operations, _validate, _validators
from mapgis_agent.operations import describe_operation, find_operations
from mapgis_agent.registry.proxy import strip_schema_titles
from mapgis_agent.registry.schemas import internal_manifest, legacy_manifest
from mapgis_agent.response_codec import compact_json_bytes


ROOT = Path(__file__).resolve().parents[1]
PYTHON = [sys.executable, '-s', '-B', '-X', 'utf8']
DIRECT = {
    'mapgis_read_features', 'mapgis_make_work_copy', 'mapgis_prepare_patch',
    'mapgis_prepare_file_operation', 'mapgis_prepare_native_project', 'mapgis_prepare_project_plot',
}
HINTS = {'readOnlyHint', 'destructiveHint', 'idempotentHint', 'openWorldHint'}
_COLD = """
import os, sys
sys.path.insert(0, sys.argv[1])
from mapgis_agent.server import build_server
server = build_server(sys.argv[2], 'hybrid')
print(os.getpid(), flush=True)
input()
import asyncio, json
from mapgis_agent.server import registered_input_schemas
from mapgis_agent import MapGISClient
heavy = {'numpy', 'pandas', 'shapely', 'geopandas', 'pymapgis', 'scipy', 'ezdxf', 'openpyxl',
         'networkx', 'rasterio', 'cv2', 'mapgis_agent.core', 'mapgis_agent.features',
         'mapgis_agent.native_project', 'mapgis_agent.registry.legacy'}
async def check():
    assert len(await server.list_tools()) == 21
    assert len(registered_input_schemas()) == 123
    for key in ['project.state', 'file.features', 'drc.audit', 'native.l2_probe', 'interchange.export']:
        result = await server.call_tool('mapgis_discover', {'operation_id': key})
        assert result['input_schema']['properties']
    assert (await server.call_tool('mapgis_discover', {'query': 'projection'}))['count']
    assert MapGISClient(sys.argv[2]).describe('project.state')['input_schema']
asyncio.run(check())
print(json.dumps(sorted(heavy.intersection(sys.modules) | {m for m in sys.modules if m.startswith('mapgis_agent.tools.')})))
"""


def test_hybrid_cold_start_and_first_descriptions(tmp_path):
    # Measure process launch through completed construction. Read RSS from the
    # real interpreter PID (not the Windows venv launcher), outside the child.
    samples = []
    for _ in range(5):
        start = perf_counter()
        with subprocess.Popen([*PYTHON, '-c', _COLD, str(ROOT / 'src'), str(tmp_path)],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              text=True, encoding='utf8') as child:
            try:
                ready = child.stdout.readline()
                wall_ms = (perf_counter() - start) * 1000
                assert ready, child.stderr.read()
                rss = psutil.Process(int(ready)).memory_info().rss / 2**20
                stdout, stderr = child.communicate('\n', timeout=20)
            finally:
                if child.poll() is None:
                    child.kill()
                    child.wait()
        assert child.returncode == 0, stderr
        assert json.loads(stdout) == []
        samples.append((wall_ms, rss))
    print('hybrid cold (wall ms, RSS MiB)', samples)
    assert median(t for t, _ in samples) <= 5000, samples
    assert max(rss for _, rss in samples) <= 75, samples
    assert not (tmp_path / 'evidence').exists()


def test_manifest_profiles_and_provider_fallback(tmp_path):
    subprocess.run([*PYTHON, str(ROOT / 'src/mapgis_agent/registry/manifest_builder.py'), '--check'],
                   check=True, timeout=20)
    code = """
import sys
sys.path.insert(0, sys.argv[1])
sys.modules['cv2'] = None
from mapgis_agent.registry.bindings import bind_family, ToolContext
from mapgis_agent.registry.schemas import legacy_manifest
from mapgis_agent.core import BridgeError
ctx = ToolContext(sys.argv[2])
specs = legacy_manifest()
assert len(specs) == 123
tools = {}
for family in {row['family'] for row in specs.values()}:
    tools.update(bind_family(family, ctx))
assert tools.keys() == specs.keys()
props = tools['mapgis_prepare_native_scene'].parameters['properties']
assert props['parameters']['additionalProperties'] is True
assert props['texture']['anyOf'][0] == {'type': 'object', 'additionalProperties': True}
assert props['line_overlay']['anyOf'][0]['$ref'].endswith('LineOverlayInput')
try:
    tools['mapgis_prepare_native_plot'].fn([], {}, 'missing-cv')
except BridgeError as error:
    assert str(error).startswith('PROVIDER_UNAVAILABLE')
else:
    raise AssertionError('missing provider was accepted')
"""
    subprocess.run([*PYTHON, '-c', code, str(ROOT / 'src'), str(tmp_path)], check=True, timeout=45)


def test_all_manifests_hints_async_proxies_and_list_budgets(tmp_path):
    async def run():
        snapshots = {}
        for surface, count, limit in [('legacy', 123, None), ('compact', 15, 8200), ('hybrid', 21, 13000)]:
            server = entry.build_server(tmp_path / surface, surface)
            tools = await server.list_tools()
            assert len(tools) == count
            snapshots[surface] = {tool.name: tool for tool in tools}
            payload = ListToolsResult(tools=tools).model_dump_json(by_alias=True, exclude_none=True).encode()
            if limit:
                assert len(payload) <= limit
            for tool in tools:
                assert all(type(getattr(tool.annotations, hint)) is bool for hint in HINTS)
                if surface != 'legacy':
                    assert server._tool_manager.get_tool(tool.name).is_async
                    if tool.name not in DIRECT:
                        assert 'title' not in tool.inputSchema
            if surface == 'legacy':
                assert list(snapshots[surface]) == list(legacy_manifest())
                all_bound = _Operations(server, tmp_path / surface).tools
                for name, spec in (legacy_manifest() | internal_manifest()).items():
                    bound = all_bound[name]
                    assert bound.parameters == spec['parameters']
                    assert bound.description == spec['description']
                    assert bound.annotations.model_dump(exclude_none=True) == spec['annotations']
                    assert bound.is_async is spec['is_async']
        assert snapshots['hybrid'].keys() - snapshots['compact'].keys() == DIRECT
        for name in DIRECT:
            public = snapshots['hybrid'][name]
            assert len(public.description) <= 280
            assert to_json(public.inputSchema) == to_json(snapshots['legacy'][name].inputSchema)

    asyncio.run(run())


def test_strip_titles_preserves_names_and_literal_json():
    field = {'title': 'Auto', 'type': 'object', 'default': {'title': 'business'},
             'examples': [{'title': 'example'}]}
    schema = {'title': 'Root', 'properties': {'title': deepcopy(field)},
              '$defs': {'title': {'anyOf': [deepcopy(field), {'type': 'null'}]}}}
    strip_schema_titles(schema)
    expected = {k: v for k, v in field.items() if k != 'title'}
    assert schema == {'properties': {'title': expected}, '$defs': {'title': {'anyOf': [expected, {'type': 'null'}]}}}


def test_lazy_single_family_run_and_dynamic_description(tmp_path, monkeypatch):
    operations = _Operations(None, tmp_path)
    operations.describe('project.state', 'hybrid')
    assert not operations.tools and operations._bridge is None
    first, _ = operations._route('file.features')
    assert operations._route(first.name)[0] is first
    assert set(operations.tools) == {k for k, v in legacy_manifest().items() if v['family'] == 'files'}
    assert operations._bridge is None
    hybrid = entry.build_server(tmp_path, 'hybrid')
    legacy = entry.build_server(tmp_path, 'legacy')
    original = entry.describe_operation

    def replaced(*args):
        return original(*args) | {'execution': {'tool': 'unregistered'}}

    monkeypatch.setattr(entry, 'describe_operation', replaced)
    monkeypatch.setattr(_Operations, 'run', staticmethod(lambda tool, args: {'name': tool.name, 'bound': args}))

    async def run():
        [raw] = await legacy.call_tool('mapgis_describe_operation', {'operation_id': 'file.inspect'})
        assert json.loads(raw.text)['execution_status'] == 'MCP_TOOL_NOT_LOADED'
        args = {'file': 'file.wt', 'expected_sha256': 'a' * 64, 'limit': 2}
        expected = {'name': 'mapgis_read_features', 'bound': args}
        assert await hybrid.call_tool('mapgis_read_features', args) == expected
        assert await hybrid.call_tool('mapgis_inspect', {'op_id': 'file.features', 'arguments': args}) == expected
        rejected = await hybrid.call_tool('mapgis_read_features', args | {'extra': True})
        assert rejected.isError and rejected.structuredContent['error_code'] == 'INVALID_TOOL_ARGUMENTS'

    asyncio.run(run())


def test_validators_reuse_by_content_but_track_changes(tmp_path):
    from mapgis_agent.core import BridgeError
    first, second = [entry.build_server(tmp_path, 'compact')._tool_manager.get_tool('mapgis_discover')
                     for _ in range(2)]
    _validate(first, {'query': 'test'})
    key = (first.name, sha256(compact_json_bytes(first.parameters)).digest())
    cached = _validators[key]
    _validate(second, {'query': 'test'})
    assert _validators[key] is cached
    first.parameters['properties']['query']['type'] = 'integer'
    with pytest.raises(BridgeError, match='INVALID_TOOL_ARGUMENTS'):
        _validate(first, {'query': 'test'})
    _validate(second, {'query': 'test'})


def test_real_client_stdio_compact_and_structured_only(tmp_path, monkeypatch):
    # Capture the actual decoded JSON-RPC lines before the SDK parses them.
    # Do not include initialization/list traffic in the response budget.
    import geopandas as gpd
    from pymapgis import Writer
    from shapely.geometry import Point

    source = tmp_path / 'points.wt'
    Writer(gpd.GeoDataFrame({'ID': list(range(1, 51))},
                            geometry=[Point(120 + i / 1000, 30) for i in range(50)],
                            crs='EPSG:4326')).to_file(source)
    calls = [('mapgis_discover', {'query': '投影'}),
             ('mapgis_read_features', {'file': str(source), 'expected_sha256': sha256(source.read_bytes()).hexdigest()})]
    receive = stdio.TextReceiveStream
    chunks = []

    async def capture(*args, **kwargs):
        async for chunk in receive(*args, **kwargs):
            chunks.append(chunk)
            yield chunk

    monkeypatch.setattr(stdio, 'TextReceiveStream', capture)

    async def measure(structured_only):
        env = {'MAPGIS_MCP_WIRE_MODE': 'structured_only'} if structured_only else {}
        params = StdioServerParameters(command=sys.executable, args=[
            *PYTHON[1:], str(ROOT / 'scripts/launch_mcp.py'), '--root', str(tmp_path), '--surface', 'hybrid',
        ], env=env)
        payloads = []
        size = original_size = 0
        async with stdio.stdio_client(params) as streams, ClientSession(*streams) as session:
            await session.initialize()
            assert len((await session.list_tools()).tools) == 21
            for name, arguments in calls:
                chunks.clear()
                response = await session.call_tool(name, arguments)
                assert not response.isError and isinstance(response.structuredContent, dict)
                payload = response.structuredContent
                payloads.append(payload)
                raw = ''.join(chunks).encode('utf8')
                frame = json.loads(raw)
                assert frame['result']['structuredContent'] == payload
                assert raw == to_json(frame) + b'\n'
                size += len(raw)
                if structured_only:
                    assert not response.content
                else:
                    [text] = response.content
                    assert text.text.encode('utf8') == compact_json_bytes(payload)
                    assert json.loads(text.text) == payload
                    assert '\n' not in text.text
                # The SDK's default dict adapter embeds json.dumps(..., indent=2).
                frame['result']['content'] = [{'type': 'text', 'text': json.dumps(payload, indent=2)}]
                original_size += len(to_json(frame)) + 1
            bad = await session.call_tool('mapgis_inspect', {'op_id': 'no.such.id', 'arguments': {}})
            assert bad.isError and bad.structuredContent['error_code'] == 'UNKNOWN_OPERATION'
            assert json.loads(bad.content[0].text) == bad.structuredContent
        return payloads, size, original_size

    dual, dual_size, baseline = asyncio.run(asyncio.wait_for(measure(False), timeout=30))
    single, single_size, other_baseline = asyncio.run(asyncio.wait_for(measure(True), timeout=30))
    assert dual == single and baseline == other_baseline
    assert dual[0]['count'] > 0 and len(dual[1]['collection']['features']) == 50
    assert dual_size <= baseline * 0.79
    assert single_size <= baseline * 0.40


def test_programmatic_stdio_run_first_native_import_does_not_wait_for_second_request(tmp_path):
    # On Windows, blocking on fd 0 used to stall NumPy initialization. There
    # must be no second request to release that read while the first is pending.
    code = """
import sys
sys.path.insert(0, sys.argv[1])
from mapgis_agent.server import build_server
build_server(sys.argv[2], 'hybrid').run(transport='stdio')
"""

    async def run():
        params = StdioServerParameters(command=sys.executable, args=[
            *PYTHON[1:], '-c', code, str(ROOT / 'src'), str(tmp_path)])
        async with stdio.stdio_client(params) as streams, ClientSession(*streams) as client:
            await client.initialize()
            assert len((await client.list_tools()).tools) == 21
            result = await client.call_tool('mapgis_tx_manage', {'action': 'current_epoch'})
            assert not result.isError and result.structuredContent == {'epoch': 0}

    asyncio.run(asyncio.wait_for(run(), timeout=20))


def test_same_size_same_timestamp_config_change(tmp_path):
    path = tmp_path / 'config.local.json'
    before = b'{"mapgis_installation":"example","native_backend_legacy_dep_compatibility":false}'
    after = before.replace(b'false', b'true ')
    path.write_bytes(before)
    prior = path.stat()
    assert describe_operation(tmp_path, 'native.workspace')['availability'] == 'LEGACY_HOST_DISABLED'
    path.write_bytes(after)
    os.utime(path, ns=(prior.st_atime_ns, prior.st_mtime_ns))
    assert path.stat().st_size == prior.st_size and path.stat().st_mtime_ns == prior.st_mtime_ns
    assert describe_operation(tmp_path, 'native.workspace')['availability'] == 'EXACT_BUILD_AND_LICENCE_CHECKED_PER_CALL'


@pytest.mark.parametrize('surface', ['compact', 'hybrid'])
def test_mapgis_bench_discovery(tmp_path, surface, monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT))
    from benchmarks.mapgis_bench.run_bench import Case, TASKS

    async def measure():
        server = entry.build_server(tmp_path, surface)
        async with create_connected_server_and_client_session(server) as client:
            names = {tool.name for tool in (await client.list_tools()).tools}
            case = Case(tmp_path, surface, client, names, {})
            return {task.id: await case.discover(task) for task in TASKS}

    rows = asyncio.run(measure())
    misses = [key for key, row in rows.items() if not row['hit']]
    print(surface, len(rows) - len(misses), '/', len(rows), 'misses', misses)
    assert len(rows) == 30 and len(misses) <= 3
    assert all(rows[task.id]['hit'] for task in TASKS if task.expected_ops)
    assert rows['B03']['top5_ids'][0] == 'work.copy'
    assert describe_operation(tmp_path, 'work.copy')['execution']['tool'] == 'mapgis_make_work_copy'
    assert not find_operations(tmp_path, 'qzxwxyz9999 完全无关的冰淇淋')['operations']


def test_reconcile_dispatch_decodes_receipt_once(monkeypatch):
    from mapgis_agent.tools import reconcile

    db = sqlite3.connect(':memory:')
    with closing(db):
        db.row_factory = sqlite3.Row
        db.execute('CREATE TABLE commands(id TEXT, receipt TEXT)')
        db.executemany('INSERT INTO commands VALUES (?,?)', [
            ('known', '{"artifact_type":"plot.export"}'), ('other', '{"artifact_type":"unregistered"}')])
        calls = []
        bridge = SimpleNamespace(connect=lambda: db)
        handlers = {}
        reconcile.register(SimpleNamespace(bridge=bridge), lambda fn: handlers.setdefault(fn.__name__, fn))
        run = handlers['mapgis_reconcile_artifact']
        loads = json.loads

        def decode(raw):
            calls.append(raw)
            return loads(raw)

        monkeypatch.setattr(reconcile, 'json', SimpleNamespace(loads=decode))
        monkeypatch.setattr(reconcile, 'import_module', lambda module, package: SimpleNamespace(
            reconcile_plot_export=lambda owner, key: (module, owner, key),
            reconcile_bundle=lambda owner, key: (module, owner, key)))
        assert len(reconcile._HANDLERS) == 25
        assert run('known') == ('..plot_export', bridge, 'known')
        assert len(calls) == 1
        assert run('other') == ('..artifacts', bridge, 'other')
        assert run('missing') == ('..artifacts', bridge, 'missing')
        assert len(calls) == 2


@pytest.mark.parametrize('block_all', [False, True])
def test_sqlite_terminal_write_error_never_leaves_running(tmp_path, block_all, caplog):
    effects = []

    def operation():
        effects.append('once')
        return {'output': 'sensitive-result'}

    with closing(JobManager(tmp_path)) as manager:
        with manager._connect() as db:
            column = 'state' if block_all else 'result_json'
            db.execute(f"""CREATE TRIGGER reject_finish BEFORE UPDATE OF {column} ON jobs
                           WHEN OLD.state='RUNNING' BEGIN SELECT RAISE(ABORT, 'injected SQLite write failure'); END""")
        job = manager.submit('inspect', operation, request_id='finish-fault')
    assert 'injected SQLite write failure' in caplog.text
    with closing(JobManager(tmp_path)) as observer:
        status = observer.status(job['job_id'])
        assert status['state'] == 'FAILED' and status['stage'] == 'result_write_failed'
        assert status['result'] is None and status['error']['error_code'] == 'INTERNAL_ERROR'
        assert 'injected SQLite' not in json.dumps(status)
        assert observer.list_jobs()[0]['state'] == 'FAILED'
        with observer._connect() as db:
            db.execute('DROP TRIGGER reject_finish')
        assert observer.submit('inspect', operation, request_id='finish-fault')['state'] == 'FAILED'
        with observer._connect() as db:
            row = db.execute('SELECT state,result_json,error_json FROM jobs WHERE job_id=?', (job['job_id'],)).fetchone()
            assert row['state'] == 'FAILED' and row['result_json'] is None and json.loads(row['error_json'])
    assert effects == ['once']
