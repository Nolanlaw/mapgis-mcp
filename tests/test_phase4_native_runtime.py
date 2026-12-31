"""Regression tests for native validation, process lifetime and concurrent leases."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
import asyncio
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
from threading import Barrier, Event, Lock
import time
from types import SimpleNamespace

import geopandas as gpd
import psutil
import pytest
from pymapgis import Writer
from shapely.geometry import Point, box, mapping

from mapgis_agent import native_backend as backend, worker_pool, workspace
from mapgis_agent.core import Bridge, BridgeError, read_native, sha
from mapgis_agent.creation import prepare_creation
from mapgis_agent.deletion import prepare_deletion
from mapgis_agent.native_runtime import job_guard, license as licensing, process as runtime_process
from mapgis_agent.providers import MapGIS67Provider
from mapgis_agent.topology import validate_wp_topology


def points(path, count=1):
    Writer(gpd.GeoDataFrame({'ID': list(range(count))},
                             geometry=[Point(i, 1) for i in range(count)])).to_file(path)
    return path


def test_validate_full_deletion_set_beyond_display_limit(tmp_path):
    bridge = Bridge(tmp_path)
    source = points(tmp_path / 'work' / 'before.wt', 1003)
    params = {'record_ids': list(range(1, 1001))}
    for count in (1000, 1001):
        request = f'remove-{count}'
        prepare_deletion(bridge, str(source), sha(source.read_bytes()), list(range(1, count + 1)), request)
        candidate = Path(bridge.apply(request)['output'])
        diff = backend.compare_native_files(str(source), str(candidate), limit=1000)
        assert diff['counts']['removed'] == count
        assert diff['removed_ids'] == params['record_ids']
        assert diff['ids_truncated']['removed'] is (count > 1000)
        if count == 1000:
            assert backend._validate(source, candidate, 'feature.delete', params)[0] == candidate.read_bytes()
        else:
            with pytest.raises(BridgeError, match='NATIVE_RESULT_DIFF: deletion mismatch'):
                backend._validate(source, candidate, 'feature.delete', params)


@pytest.mark.parametrize('retire,regions,arcs,valid', [
    (False, 2, 4, True), (True, 2, 3, True), (False, 3, 4, False), (True, 2, 4, False)])
def test_wp_delete_regions_and_orphan_arcs(tmp_path, retire, regions, arcs, valid):
    bridge = Bridge(tmp_path)
    crs = {'kind': 'local', 'name': 'test WP', 'unit': 'unknown', 'axis_order': 'xy',
           'reference_sha256': '0' * 64}
    features = [{'type': 'Feature', 'id': str(i), 'geometry': mapping(box(x, 0, x + 10, 10)),
                 'properties': {'ID': i}} for i, x in enumerate((0, 10, 30), 1)]
    prepare_creation(bridge, {'type': 'FeatureCollection', 'features': features},
                     {'name': 'regions.wp', 'map_scale': 1000, 'crs': crs}, 'make')
    source = Path(bridge.apply('make')['output'])
    blob, _, sections = read_native(source)
    assert struct.unpack_from('<I12xI', blob, 260) == (4, 3)
    assert validate_wp_topology(source)['shared_arcs'] == 1
    data = bytearray(blob)
    data[sections[8][0] + 2 * 40] = 0
    for arc in range(1, 5):
        pos = sections[3][0] + arc * 24 + 8
        owners = struct.unpack_from('<ii', blob, pos)
        remaining = [0 if n == 2 else n for n in owners]
        struct.pack_into('<ii', data, pos, *remaining)
        if retire and 2 in owners and not any(remaining):
            data[sections[0][0] + arc * 57] = 0
    struct.pack_into('<I', data, 260, arcs)
    struct.pack_into('<I', data, 276, regions)
    candidate = tmp_path / 'after.wp'
    candidate.write_bytes(data)
    topology = validate_wp_topology(candidate)
    assert topology['regions'] == 2 and topology['active_arcs'] == 4 - int(retire)
    args = (source, candidate, 'feature.delete', {'record_ids': [2]})
    if valid:
        assert backend._validate(*args)[1]['removed_ids'] == [2]
    else:
        with pytest.raises(BridgeError, match='NATIVE_RESULT_DIFF'):
            backend._validate(*args)


@pytest.fixture
def configured_project(tmp_path, monkeypatch):
    program = tmp_path / 'program'
    program.mkdir()
    binary = bytearray(160)
    binary[:2] = b'MZ'
    struct.pack_into('<I', binary, 60, 64)
    binary[64:68] = b'PE\0\0'
    struct.pack_into('<H', binary, 68, 0x14c)
    (program / 'bas60.dll').write_bytes(binary)
    monkeypatch.setitem(backend.PROFILE, 'bas60.dll', sha(binary))
    server = tmp_path / 'DogServer67.exe'
    server.write_bytes(b'MZ')
    config = {'mapgis_installation': str(tmp_path), 'native_backend_legacy_dep_compatibility': True,
              'license_server_executable': str(server), 'auto_start_license_server': True}
    (tmp_path / 'config.local.json').write_text(json.dumps(config), encoding='utf8')
    return config


def test_probe_and_configuration_never_launch(tmp_path, monkeypatch, configured_project):
    from mapgis_agent.server import build_server

    config = configured_project
    calls = []

    class ForbiddenPopen(subprocess.Popen):
        def __init__(self, *args, **kwargs):
            calls.append(args)
            raise AssertionError('FORBIDDEN_POPEN')

    monkeypatch.setattr(subprocess, 'Popen', ForbiddenPopen)
    monkeypatch.setattr(backend, '_find_running_license_server', lambda _: None)
    MapGIS67Provider().probe(tmp_path)
    assert backend.backend_configuration(tmp_path)[1] == tmp_path / 'program' / 'bas60.dll'
    assert not backend.probe_license_server(config)['started']
    server = build_server(tmp_path, 'compact')
    assert 'loaded_runtime' in asyncio.run(server.call_tool('mapgis_environment', {}))
    inspection = asyncio.run(server.call_tool('mapgis_inspect', {'op_id': 'provider.inspect', 'arguments': {}}))
    assert any(p['provider_id'] == 'mapgis67' for p in inspection['providers'])
    assert calls == []


def test_com_launch_checks_licence_after_read_only_configuration(tmp_path, monkeypatch, configured_project):
    from mapgis_agent import native_com

    folder = tmp_path / 'work' / 'artifacts' / 'job' / 'native'
    folder.mkdir(parents=True)
    calls = []

    def missing(cmd, **options):
        calls.append(cmd)
        raise OSError('simulated unavailable server')

    monkeypatch.setattr(native_com, 'NativePathAlias',
                        lambda path, **kw: nullcontext(SimpleNamespace(path=path)))
    monkeypatch.setattr(backend, '_find_running_license_server', lambda _: None)
    monkeypatch.setattr(subprocess, 'Popen', missing)
    executable, dll = backend.backend_configuration(tmp_path)
    backend._license_for_child([str(executable), 'com', str(dll)], tmp_path / 'other' / 'work')
    assert not calls
    with pytest.raises(BridgeError, match='LICENSE_SERVER_UNAVAILABLE'):
        native_com.invoke_com(tmp_path, folder, folder, 'subset', 'in.wt', 'out.wt', 'selection.txt', 'com.json')
    assert calls == [[configured_project['license_server_executable']]]
    assert not (folder / 'com.json.started.json').exists()


def test_equal_size_mtime_rewrite_changes_profile_and_manifest(tmp_path):
    exe = tmp_path / 'worker.exe'
    manifest = tmp_path / 'native-worker.json'
    for path, read, content in [
        (exe, lambda: backend._binary_profile(*backend._file_version(exe))[0],
         lambda value: b'x' * 65536 + value.encode() + b'x' * 65536),
        (manifest, lambda: backend._worker_digest(*backend._file_version(manifest)),
         lambda value: json.dumps({'sha256': value * 64}).encode()),
    ]:
        path.write_bytes(content('a'))
        previous = read()
        stamp = path.stat().st_mtime_ns
        path.write_bytes(content('b'))
        os.utime(path, ns=(stamp, stamp))
        assert path.stat().st_mtime_ns == stamp
        assert read() != previous
    assert worker_pool._binary_identity(exe)[1] == sha(exe.read_bytes())


@pytest.fixture
def pool_case(tmp_path, monkeypatch):
    exe, dll = tmp_path / 'worker.bin', tmp_path / 'bas.bin'
    exe.write_bytes(b'worker')
    dll.write_bytes(b'library')
    files = [points(tmp_path / f'{i}.wt') for i in range(6)]
    active = set()
    lock = Lock()
    control = SimpleNamespace(files=files, entered=Event(), release=Event(), calls=0, peak=0,
                              pause=False, delay=0.0, fail=False, active=active)

    class Buffer:
        def __init__(self, executable, library, state, folder):
            assert (executable, library) == (exe, dll)
            with lock:
                control.calls += 1
                self.process = SimpleNamespace(pid=control.calls, returncode=None,
                                               poll=lambda: self.process.returncode)
                active.add(self.process.pid)
                control.peak = max(control.peak, len(active))
            control.entered.set()
            if control.pause:
                assert control.release.wait(3)
            time.sleep(control.delay)
            if control.fail:
                control.fail = False
                self.close()
                raise OSError('injected startup failure')
            self.active = 1
            self.started = time.time()
            self.desktop = SimpleNamespace(name='test')

        def ask(self, operation):
            assert operation == 'status'
            return {'revision': 0, 'active': 1}

        def close(self):
            with lock:
                active.remove(self.process.pid)
                self.process.returncode = 0

    monkeypatch.setattr(worker_pool, '_warm_pools', {})
    monkeypatch.setattr(worker_pool, '_NativeBuffer', Buffer)
    monkeypatch.setattr(worker_pool, '_guard_owned_process', lambda proc: nullcontext())
    monkeypatch.setattr(worker_pool, 'backend_configuration', lambda root: (exe, dll))
    monkeypatch.setattr(worker_pool._Slot, 'rss_mb', lambda _: 3)
    try:
        yield control
    finally:
        control.release.set()
        worker_pool.close_warm_pools()
        assert not active


def test_four_parallel_starts_and_unrelated_retirement(tmp_path, pool_case):
    case = pool_case
    pool = worker_pool.get_warm_pool(tmp_path, max_workers=4)
    case.delay = 0.15
    barrier = Barrier(5)

    def inspect(file):
        barrier.wait(timeout=3)
        return pool.inspect_warm(file)

    with ThreadPoolExecutor(4) as executor:
        jobs = [executor.submit(inspect, file) for file in case.files[:4]]
        start = time.perf_counter()
        barrier.wait(timeout=3)
        assert case.entered.wait(1)
        retire = time.perf_counter()
        assert pool.retire_path(case.files[4]) == 0
        latency = time.perf_counter() - retire
        results = [j.result(timeout=2) for j in jobs]
        elapsed = time.perf_counter() - start
    print(f'4 starts {elapsed*1000:.2f} ms, retire_path {latency*1000:.2f} ms, peak {case.peak}')
    assert elapsed < .350 and latency < .100
    assert case.peak == 4 and len({r['pid'] for r in results}) == 4
    assert not pool._starting and pool._in_flight_starts == 0


def test_one_flight_per_key_and_capacity(tmp_path, pool_case):
    case = pool_case
    case.delay = .04
    pool = worker_pool.get_warm_pool(tmp_path, max_workers=2)
    with ThreadPoolExecutor(6) as executor:
        same = list(executor.map(pool.inspect_warm, [case.files[0]] * 6))
        assert case.calls == 1 and len({r['pid'] for r in same}) == 1
        assert sum(r['reused_session'] for r in same) == 5
        list(executor.map(pool.inspect_warm, case.files[1:]))
    assert case.peak == 2 and len(pool._slots) == 2


@pytest.mark.parametrize('action', ['retire', 'close', 'fail'])
def test_mid_start_cleanup_and_wakeup(tmp_path, pool_case, action):
    case = pool_case
    case.pause = True
    pool = worker_pool.get_warm_pool(tmp_path, max_workers=2)
    source = case.files[0]
    with ThreadPoolExecutor(3) as executor:
        job = executor.submit(pool.inspect_warm, source)
        assert case.entered.wait(1)
        try:
            if action == 'retire':
                assert pool.retire_path(source) == 1
                assert pool.retire_path(source) == 0
            elif action == 'close':
                closing = executor.submit(pool.close)
                with pool._condition:
                    assert pool._condition.wait_for(lambda: pool._closed, timeout=1)
            else:
                case.fail = True
                waiting = executor.submit(pool.inspect_warm, source)
        finally:
            case.release.set()
        if action == 'fail':
            with pytest.raises(OSError, match='startup failure'):
                job.result(timeout=2)
            assert waiting.result(timeout=2)['pid'] == 2
        else:
            with pytest.raises(BridgeError, match='NATIVE_POOL_(CLOSED|RETIRED)'):
                job.result(timeout=2)
            if action == 'close':
                closing.result(timeout=2)
            assert not case.active and not pool._slots
            assert not list(pool.work_dir.glob('session-*'))
        assert not pool._starting and not pool._closing


def test_bounded_pool_registry_and_history(tmp_path, pool_case, monkeypatch):
    monkeypatch.setattr(worker_pool, '_MAX_WARM_POOLS', 2)
    pools = [worker_pool.get_warm_pool(tmp_path / str(i)) for i in range(3)]
    assert pools[0]._closed and len(worker_pool._warm_pools) == 2
    pool = pools[-1]
    assert pool._started_processes.maxlen == pool._retirements.maxlen == 256
    json.dumps([pool.started_processes, pool.retirements])


@pytest.mark.parametrize('legacy_race', [False, True])
def test_prepare_vs_reconcile_never_reports_losing_state(tmp_path, monkeypatch, legacy_race):
    bridge = Bridge(tmp_path)
    source = points(tmp_path / 'work' / 'points.wt')
    paused, resume = Event(), Event()
    monkeypatch.setattr(backend, 'backend_configuration', lambda root: (Path('worker'), Path('dll')))

    def invoke(exe, dll, folder, kind, operation, output=None):
        if operation == 'resave':
            paused.set()
            assert resume.wait(4)
            output.write_bytes(source.read_bytes())
            return {'pid': 100}
        return {'pid': 101, 'active': 1}

    monkeypatch.setattr(backend, '_invoke', invoke)
    with ThreadPoolExecutor(1) as executor:
        future = executor.submit(backend.prepare_native_operation, bridge, 'resave', str(source),
                                 sha(source.read_bytes()), {}, 'race')
        assert paused.wait(2)
        try:
            if legacy_race:
                # Emulate a concurrent controller which lacks the new producer information.
                monkeypatch.setattr(backend, 'is_producer_alive', lambda *a: False)
                with pytest.raises(FileNotFoundError):
                    backend.reconcile_native_request(bridge, 'race')
                assert bridge.status('race')['state'] == 'FAILED'
            else:
                assert backend.reconcile_native_request(bridge, 'race')['state'] == 'RUNNING'
        finally:
            resume.set()
        result = future.result(timeout=3)
    assert result['state'] == bridge.status('race')['state'] == ('FAILED' if legacy_race else 'PREPARED')
    if legacy_race:
        assert 'candidate_sha256' not in result and result['failure']


def test_recover_running_save_preserves_live_producer_and_reconciles_disk(tmp_path, monkeypatch):
    bridge = Bridge(tmp_path)
    registry = workspace.NativeWorkspaces(bridge)
    folder = registry._folder('editing')
    folder.mkdir(parents=True)
    source = points(folder / 'buffer.wt')
    blob = source.read_bytes()
    pending = {'action': 'save', 'id': 'save', 'hash': 'payload', 'bridge_request': 'publication'}
    state = {'id': 'editing', 'revision': 1, 'active': 1, 'native_type': 'POINT', 'dirty': True,
             'checkpoint': str(source), 'checkpoint_sha256': sha(blob), 'state': 'LOST',
             'requests': {}, 'pending': pending}
    registry._write_state(folder, state)
    stage = tmp_path / 'work' / 'job'
    stage.mkdir()
    (stage / 'input.wt').write_bytes(blob)
    (stage / 'candidate.wt').write_bytes(blob)
    events = [{'event': 'host', 'pid': 100, 'bits': 32, 'dep_flags': 0}, {'event': 'complete'}]
    receipt = {'id': 'publication', 'kind': 'NATIVE', 'source': str(source), 'operation': 'resave',
               'stage': str(stage), 'parameters': {}, 'output': str(tmp_path / 'deliverables' / 'job' / 'out.wt'),
               'producer': {'pid': os.getpid(), 'start': psutil.Process().create_time()}}
    with bridge.connect() as db:
        db.execute('INSERT INTO commands VALUES (?,?,?,?,?,?,?,?)',
                   ('publication', 'hash', 'RUNNING', str(source), blob, b'', '[]', json.dumps(receipt)))
    monkeypatch.setattr(backend, 'backend_configuration', lambda root: (Path('worker'), Path('dll')))
    checks = []

    def reopen(exe, dll, folder, kind, operation):
        checks.append(operation)
        return {'pid': 101, 'active': 1}

    monkeypatch.setattr(backend, '_invoke', reopen)
    monkeypatch.setattr(registry, '_start', lambda folder, state: None)
    try:
        first = registry.execute('recover', 'editing', {}, 1)
        assert first['pending_request'] == 'save' and first['recovery'] == 'pending_producer_running'
        assert not checks and registry._load('editing')[1]['pending'] == pending
        receipt['producer']['start'] -= 1  # Same PID, different producer.
        with bridge.connect() as db:
            db.execute('UPDATE commands SET receipt=? WHERE id=?', (json.dumps(receipt), 'publication'))
        uncertain = registry.execute('recover', 'editing', {}, 1)
        assert uncertain['pending_request'] == 'save' and uncertain['recovery'] == 'pending_reconciliation'
        assert bridge.status('publication')['state'] == 'RUNNING' and not checks
        (stage / 'invoke.json.stdout').write_text('\n'.join(map(json.dumps, events)), encoding='utf8')
        result = registry.execute('recover', 'editing', {}, 1)
        assert result['pending_request'] is None and not result['dirty'] and not result['replayed']
        assert result['recovery'] == 'reconciled_without_replay' and checks == ['inspect']
        assert bridge.status('publication')['output_matches']
        assert Path(result['saved_output']).read_bytes() == blob
    finally:
        registry.close_all()


def test_concurrent_license_start_identity_and_pid_reuse(tmp_path, monkeypatch):
    server = tmp_path / 'DogServer67.exe'
    server.write_bytes(b'fake')
    config = {'auto_start_license_server': True, 'license_server_executable': str(server)}
    launched, found, probes = [], [], []
    identity = SimpleNamespace(created=12.0, name=server.name, running=False)
    process = SimpleNamespace(pid=411, create_time=lambda: identity.created, name=lambda: identity.name,
                              exe=lambda: str(server), is_running=lambda: identity.running, poll=lambda: None)

    def find(path):
        found.append(path)
        return process.pid if identity.running else None

    def spawn(*args, **kwargs):
        time.sleep(.02)
        launched.append(args)
        identity.running = True
        return process

    def ready(timeout):
        probes.append(timeout)
        return len(probes) >= 2

    monkeypatch.setattr(licensing, '_license_pids', {})
    monkeypatch.setattr(backend, '_find_running_license_server', find)
    monkeypatch.setattr(licensing, 'port_ready', ready)
    monkeypatch.setattr(licensing.psutil, 'Process', lambda pid: process)
    monkeypatch.setattr(backend.subprocess, 'Popen', spawn)
    with ThreadPoolExecutor(8) as executor:
        results = list(executor.map(lambda _: backend.ensure_license_server(tmp_path, config), range(8)))
    assert len(launched) == 1 and sum(r['started'] for r in results) == 1
    assert len(probes) == 2 and all(r['running'] and r['pid'] == 411 for r in results)
    key = os.path.normcase(str(server.resolve()))
    assert licensing._license_pids[key][:2] == (411, 12.0)
    old_scans = len(found)
    identity.created = 24.0
    assert backend._license_pid(server) == 411
    assert len(found) == old_scans + 1 and licensing._license_pids[key][:2] == (411, 24.0)
    identity.name = 'unrelated.exe'
    monkeypatch.setattr(backend, '_find_running_license_server', lambda _: None)
    assert backend._license_pid(server) is None and key not in licensing._license_pids


@pytest.mark.parametrize('stderr,ready,expected', [
    ('private desktop bind', False, 'PRIVATE_DESKTOP_FAILED'),
    ('native initialization failed', False, 'LICENSE_SERVER_UNAVAILABLE'),
    ('workspace initialization', True, 'NATIVE_DLL_INIT_FAILED'),
    ('read failed', True, 'NATIVE_CHILD_FAILED')])
def test_native_failure_classification(monkeypatch, stderr, ready, expected):
    monkeypatch.setattr(runtime_process, 'probe_license_server', lambda cfg: {'running': ready})
    assert runtime_process.child_failure(stderr).startswith(expected)


@pytest.mark.parametrize('blocked', ['write', 'flush'])
def test_stdin_write_and_flush_deadline(blocked):
    release, finished = Event(), Event()

    def stall():
        release.wait(3)
        finished.set()

    def write(data):
        if blocked == 'write':
            stall()
        return len(data)

    stream = SimpleNamespace(write=write, flush=stall if blocked == 'flush' else lambda: None)
    try:
        start = time.perf_counter()
        with pytest.raises(TimeoutError, match='NATIVE_STDIN_TIMEOUT'):
            runtime_process.write_stdin_with_timeout(stream, b'hello', .05)
        assert time.perf_counter() - start < .5
    finally:
        release.set()
        assert finished.wait(1)


@pytest.mark.skipif(os.name != 'nt', reason='Windows Job Object')
def test_suspended_child_bound_before_resume_and_tree_reaped(tmp_path, monkeypatch):
    import win32job

    resume = job_guard._resume
    assigned = []
    marker = tmp_path / 'descendant.pid'

    def verify(process):
        assert not marker.exists()
        assigned.append(win32job.IsProcessInJob(int(process._handle), process._mapgis_guard.job))
        resume(process)

    monkeypatch.setattr(job_guard, '_resume', verify)
    child = ("import subprocess, sys, time, pathlib; "
             "p=subprocess.Popen([sys.executable, '-B', '-c', 'import time;time.sleep(20)']); "
             "pathlib.Path(sys.argv[1]).write_text(str(p.pid)); time.sleep(20)")
    with job_guard.owned_process([sys.executable, '-B', '-c', child, str(marker)],
                                 creationflags=subprocess.CREATE_NO_WINDOW) as process:
        assert assigned == [True] and process.job_guarded and process.job_guard_status == 'assigned'
        deadline = time.monotonic() + 5
        while (not marker.exists() or not marker.stat().st_size) and time.monotonic() < deadline:
            time.sleep(.01)
        descendant = psutil.Process(int(marker.read_text()))
        assert descendant.is_running()
    assert process.returncode is not None
    descendant.wait(timeout=3)
    assert not descendant.is_running()


@pytest.mark.skipif(os.name != 'nt', reason='Windows process supervision')
def test_real_stalled_pipe_times_out_and_closes_all_resources(tmp_path, monkeypatch):
    original = subprocess.Popen
    child = ("import os, json, time; "
             "print(json.dumps(dict(event='ready', pid=os.getpid(), bits=32, dep_flags=0, revision=0, "
             "active=1, desktop=os.environ['MAPGIS_AGENT_DESKTOP'])), flush=True); time.sleep(30)")

    def launch(args, **kwargs):
        if args[0] == 'stub':
            # Use the interpreter itself to avoid a venv launcher's intermediate PID.
            args = [sys._base_executable, '-B', '-c', child]
        return original(args, **kwargs)

    monkeypatch.setattr(subprocess, 'Popen', launch)
    source = points(tmp_path / 'source.wt')
    state = {'revision': 0, 'checkpoint': str(source), 'native_type': 'POINT'}
    buffer = workspace._NativeBuffer(Path('stub'), Path('dll'), state, tmp_path)
    try:
        assert buffer.process.job_guarded
        buffer.timeout_seconds = .12
        start = time.perf_counter()
        with pytest.raises(BridgeError, match='NATIVE_STDIN_TIMEOUT'):
            buffer.ask('point.move', data='x' * (4 * 1024**2))
        assert time.perf_counter() - start < 2
        assert buffer.process.poll() is not None and not buffer.reader.is_alive()
        assert not buffer.path_alias.path.exists() and buffer.desktop.handle is None and buffer.error_file.closed
    finally:
        buffer.close()


@pytest.mark.parametrize('failure', ['desktop', 'spawn', 'identity', 'thread'])
def test_buffer_partial_start_releases_resources(tmp_path, monkeypatch, failure):
    opened = []
    closed = []
    state = {'revision': 0, 'checkpoint': 'stub', 'native_type': 'POINT'}

    class Resource:
        def __init__(self, name):
            if name == failure:
                raise OSError(failure)
            self.name = name
            self.path = tmp_path
            self.path_for = lambda path: path
            self.startupinfo = self.environment = None

        def __enter__(self):
            opened.append(self.name)
            return self

        def __exit__(self, *args):
            closed.append(self.name)

    def launch(*args, **kwargs):
        resource = Resource('spawn')
        resource.pid = 12
        return resource

    def fail(*args):
        raise OSError(failure)

    monkeypatch.setattr(workspace, 'NativePathAlias', lambda _: Resource('alias'))
    monkeypatch.setattr(workspace, 'PrivateDesktop', lambda: Resource('desktop'))
    monkeypatch.setattr(workspace, 'owned_process', launch)
    monkeypatch.setattr(workspace, 'stop_owned_process', lambda p: closed.append('stop'))
    monkeypatch.setattr(psutil, 'Process', fail if failure == 'identity' else
                        lambda _: SimpleNamespace(create_time=lambda: 12.0))
    monkeypatch.setattr(workspace.threading.Thread, 'start', fail)
    with pytest.raises(OSError, match=failure):
        workspace._NativeBuffer(Path('worker'), Path('dll'), state, tmp_path)
    if failure in {'identity', 'thread'}:
        assert closed.pop(0) == 'stop'
    assert closed == opened[::-1]
    log, = tmp_path.glob('native-*.stderr')
    log.rename(tmp_path / 'closed.log')  # On Windows an open stderr handle prevents this rename.


def test_ready_slot_is_available_during_a_different_start(tmp_path, pool_case):
    case = pool_case
    pool = worker_pool.get_warm_pool(tmp_path, max_workers=2)
    first = pool.inspect_warm(case.files[0])
    case.entered.clear()
    case.pause = True
    with ThreadPoolExecutor(2) as executor:
        starting = executor.submit(pool.inspect_warm, case.files[1])
        assert case.entered.wait(1)
        try:
            reused = executor.submit(pool.inspect_warm, case.files[0]).result(timeout=1)
            assert reused['pid'] == first['pid'] and not starting.done()
        finally:
            case.release.set()
        assert starting.result(timeout=2)['pid'] != first['pid']


@pytest.mark.skipif(os.name != 'nt', reason='Windows suspended process')
def test_failed_resume_cannot_leak_a_suspended_process(tmp_path, monkeypatch):
    children = []

    def fail(process):
        children.append(process)
        raise OSError('injected ResumeThread failure')

    monkeypatch.setattr(job_guard, '_resume', fail)
    with pytest.raises(BridgeError, match='NATIVE_PROCESS_GUARD'):
        backend._run_child([sys.executable, '-B', '-c', 'import time; time.sleep(20)'], tmp_path, 'failed.json')
    process, = children
    assert process.returncode is not None and process._mapgis_guard.job is None
    assert not psutil.pid_exists(process.pid)


@pytest.mark.skipif(os.name != 'nt', reason='Windows nested jobs')
def test_nested_job_denial_is_reported(monkeypatch):
    import pywintypes
    import win32job

    def deny(*args):
        raise pywintypes.error(5, 'AssignProcessToJobObject', 'access denied')

    monkeypatch.setattr(win32job, 'AssignProcessToJobObject', deny)
    monkeypatch.setattr(win32job, 'IsProcessInJob', lambda *a: True)
    with job_guard.owned_process([sys._base_executable, '-B', '-c', 'pass'],
                                 creationflags=subprocess.CREATE_NO_WINDOW) as child:
        assert not child.job_guarded and child.job_guard_status == 'nested_job_denied'
        assert child.wait(timeout=3) == 0


@pytest.mark.skipif(os.name != 'nt', reason='Windows private desktop')
@pytest.mark.parametrize('stderr,listener,expected', [
    ('private desktop open', False, 'PRIVATE_DESKTOP_FAILED'),
    ('native initialization failed', False, 'LICENSE_SERVER_UNAVAILABLE'),
    ('native initialization failed', True, 'NATIVE_DLL_INIT_FAILED')])
def test_oneshot_exit_one_diagnostic(tmp_path, monkeypatch, stderr, listener, expected):
    monkeypatch.setattr(runtime_process, 'probe_license_server', lambda cfg: {'running': listener})
    script = f'import sys; print({stderr!r}, file=sys.stderr); sys.exit(1)'
    with pytest.raises(BridgeError, match=expected):
        backend._run_child([sys.executable, '-B', '-c', script], tmp_path, 'exit.json')
    record = json.loads((tmp_path / 'exit.json').read_bytes())
    started = json.loads((tmp_path / 'exit.json.started.json').read_bytes())
    assert record['returncode'] == 1 and record['stderr'].strip() == stderr
    assert record['pid'] == started['pid'] and record['job_guarded'] and started['job_guarded']
    assert not psutil.pid_exists(started['pid'])


@pytest.mark.parametrize('fault', ['count', 'truncated', 'ids'])
def test_each_deletion_guard_fails_independently(fault):
    diff = {'before': {'count': 2}, 'after': {'count': 1}, 'counts': {'removed': 1, 'added': 0},
            'removed_ids': [1], 'ids_truncated': {'removed': False}, 'metadata_changes': {}}
    if fault == 'count':
        diff['counts']['removed'] = 2
    elif fault == 'truncated':
        diff['ids_truncated']['removed'] = True
    else:
        diff['removed_ids'] = [2]
    with pytest.raises(BridgeError, match='NATIVE_RESULT_DIFF: deletion mismatch'):
        backend._check_record_set(diff, 'feature.delete', {1}, b'', b'')
