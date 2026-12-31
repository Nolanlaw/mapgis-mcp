"""Three execution policies for the packaged, file-bound MapGIS x86 worker."""
from __future__ import annotations

import atexit
from collections import OrderedDict, deque
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
import json
import math
from pathlib import Path
import shutil
from threading import Condition, RLock
from time import perf_counter
import tempfile
import uuid

import psutil

from .foundation import BridgeError, sha
from .io.native import native_ids, stale_attribute_headers
from .snapshot import read_native
from . import native_backend as backend
from .native_runtime.identity import binary_identity as _binary_identity
from .native_runtime.job_guard import guard_owned_process as _guard_owned_process
from .native_runtime.process import read_checkpoint
from .object_store import file_sha256
from .workspace import _NativeBuffer


STRATEGIES = ('oneshot', 'sticky', 'warm_pool')
WORKSPACE_OPERATIONS = {
    'point.move', 'point.radius', 'point.style', 'point.text', 'line.replace',
    'line.smooth', 'line.resize', 'line.extend_to', 'arc.replace', 'arc.smooth', 'node.move', 'feature.delete',
}

_AbiKey = tuple[str, str, str, str]
_SlotKey = tuple[Path, str, _AbiKey]


def backend_configuration(root, *, start_license_server=False):
    if start_license_server:
        return backend._execution_configuration(root)
    return backend.backend_configuration(root)


def _invoke(*args, **kwargs):
    return backend._invoke(*args, **kwargs)


def _abi_key(executable: Path, dll: Path) -> _AbiKey:
    return (*_binary_identity(executable), *_binary_identity(dll))


def _check_limits(max_workers, max_tasks_per_worker, max_rss_mb):
    if (type(max_workers) is not int or max_workers < 1 or type(max_tasks_per_worker) is not int
            or max_tasks_per_worker < 1 or type(max_rss_mb) not in (int, float)
            or not math.isfinite(max_rss_mb) or max_rss_mb <= 0):
        raise BridgeError('NATIVE_POOL_LIMITS: positive worker, task and memory limits required')


@dataclass
class _Start:
    retire_reason: str | None = None


@dataclass
class _Slot:
    key: _SlotKey
    path: Path
    native: _NativeBuffer
    resources: ExitStack
    tasks: int = 0
    leased: bool = False
    retire_on_release: bool = False
    retire_reason: str = ''

    @property
    def pid(self):
        return self.native.process.pid

    def guard_status(self):
        return {'job_guarded': getattr(self.native.process, 'job_guarded', False),
                'job_guard_status': getattr(self.native.process, 'job_guard_status', 'unverified')}

    def rss_mb(self):
        return psutil.Process(self.pid).memory_info().rss / (1024 * 1024)


class NativeWorkerPool:
    """Lease immutable warm sessions by full path, source hash and worker ABI.

    The workspace protocol binds one file for the lifetime of a child. Read-only
    requests can reuse that clean session. An edit batch retains its child only
    until the batch returns, then always retires it. Switching files selects a
    different child or starts a fresh one.
    """

    def __init__(self, root, work_dir, *, strategy='warm_pool', max_workers=2,
                 max_tasks_per_worker=100, max_rss_mb=256):
        if strategy not in STRATEGIES:
            raise BridgeError('NATIVE_POOL_STRATEGY: choose oneshot, sticky or warm_pool')
        _check_limits(max_workers, max_tasks_per_worker, max_rss_mb)
        self.root = Path(root).resolve()
        self.work_dir = Path(work_dir).resolve()
        self.executable, self.dll = backend_configuration(self.root)
        self.abi_key = _abi_key(self.executable, self.dll)
        self.work_dir.mkdir(parents=True, exist_ok=True)
        self.strategy = strategy
        self.max_workers = 1 if strategy == 'sticky' else max_workers
        self.max_tasks_per_worker = max_tasks_per_worker
        self.max_rss_mb = max_rss_mb
        self._condition = Condition(RLock())
        self._slots = OrderedDict()
        self._starting: dict[_SlotKey, _Start] = {}
        self._closing = 0
        self._active_oneshot = 0
        self._closed = False
        self._started_processes = deque(maxlen=256)
        self._retirements = deque(maxlen=256)

    @property
    def _in_flight_starts(self):
        return len(self._starting)

    @property
    def started_processes(self):
        with self._condition:
            return list(self._started_processes)

    @property
    def retirements(self):
        with self._condition:
            return list(self._retirements)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def _source(self, file, expected_sha256=None):
        path = Path(file).resolve(strict=True)
        try:
            blob, reader, _ = read_native(path)
        except BridgeError:
            if expected_sha256 is not None and file_sha256(path) != expected_sha256:
                raise BridgeError('STALE_SOURCE') from None
            raise
        digest = sha(blob)
        if expected_sha256 is not None and digest != expected_sha256:
            raise BridgeError('STALE_SOURCE')
        return (path, digest, self.abi_key), reader

    @staticmethod
    def _copy(source, target, digest):
        shutil.copyfile(source, target)
        if file_sha256(target) != digest:
            raise BridgeError('STALE_SOURCE: copied snapshot differs from the bound digest')

    def _copy_result(self, source, digest, current, output):
        if file_sha256(source) != digest:
            raise BridgeError('STALE_DURING_NATIVE_READ')
        self._copy(current, output, digest if current == source else file_sha256(current))

    def _remove_session(self, folder):
        if folder.resolve() != folder or folder.parent != self.work_dir or not folder.name.startswith('session-'):
            raise BridgeError('NATIVE_POOL_SESSION_PATH: private session directory changed')
        shutil.rmtree(folder)

    def _authorize_start(self):
        binaries = backend._execution_configuration(self.root, backend_configuration)
        if binaries != (self.executable, self.dll) or _abi_key(*binaries) != self.abi_key:
            raise BridgeError('NATIVE_POOL_ABI_CHANGED: obtain a pool for the current build')

    def _start(self, key, reader):
        source, digest, abi = key
        self._authorize_start()
        with ExitStack() as startup, ExitStack() as resources:
            # TemporaryDirectory finalizers may run before the pool's atexit handler
            # while Windows still has the worker logs open. Own the ordering here.
            folder = Path(tempfile.mkdtemp(prefix='session-', dir=self.work_dir))
            startup.callback(self._remove_session, folder)
            path = folder / ('input' + source.suffix.lower())
            self._copy(source, path, digest)
            state = {'checkpoint': str(path), 'revision': 0, 'native_type': reader.shapeType}
            with ExitStack() as buffer:
                native = _NativeBuffer(self.executable, self.dll, state, folder)
                buffer.callback(native.close)
                resources.enter_context(_guard_owned_process(native.process))
                # Stop normally before closing the job and deleting the private snapshot.
                resources.callback(buffer.pop_all().close)
            if abi != _abi_key(self.executable, self.dll):
                raise BridgeError('NATIVE_POOL_ABI_CHANGED: worker or BAS60 changed during startup')
            if native.active != len(reader.geom):
                raise BridgeError('NATIVE_COUNT_MISMATCH: clean buffer and saved file disagree')
            startup.pop_all()  # The leased slot owns its checkpoint until retirement.
            return _Slot(key, path, native, resources.pop_all())

    def _detach(self, slot, reason):
        """Transfer an idle or released slot to a closer, still counting it against capacity."""
        self._slots.pop(slot.key)
        self._closing += 1
        return slot, reason

    def _dispose(self, slot, reason, *, keep_checkpoint=False):
        try:
            slot.resources.close()
            if not keep_checkpoint:
                self._remove_session(slot.path.parent)
        finally:
            with self._condition:
                self._closing -= 1
                self._retirements.append({'pid': slot.pid, 'reason': reason, 'tasks': slot.tasks,
                                          'exit_code': slot.native.process.returncode})
                self._condition.notify_all()

    def _invalidate_path(self, path, reason, cleanup, *, except_key=None):
        count = 0
        for key, start in self._starting.items():
            if key[0] == path and key != except_key and start.retire_reason is None:
                start.retire_reason = reason
                count += 1
        for slot in list(self._slots.values()):
            if slot.key[0] != path or slot.key == except_key or slot.retire_on_release:
                continue
            if slot.leased:
                slot.retire_on_release = True
                slot.retire_reason = reason
            else:
                cleanup.callback(self._dispose, *self._detach(slot, reason))
            count += 1
        return count

    def retire_path(self, file: str | Path, reason: str = 'invalidated_after_edit') -> int:
        """Invalidate leases, idle slots and reservations without waiting for a startup."""
        path = Path(file).resolve()
        with ExitStack() as cleanup, self._condition:
            return self._invalidate_path(path, reason, cleanup)

    def _retire_reason(self, slot, *, from_idle=False):
        if slot.retire_on_release:
            return slot.retire_reason
        if slot.native.process.poll() is not None:
            return 'exited'
        if slot.tasks >= self.max_tasks_per_worker:
            return 'task_limit'
        if not from_idle or slot.tasks:
            try:
                if slot.rss_mb() > self.max_rss_mb:
                    return 'rss_limit'
            except psutil.NoSuchProcess:
                return 'exited'
        return None

    def _finish_start(self, key, reader, start):
        try:
            slot = self._start(key, reader)
        except BaseException:
            with self._condition:
                del self._starting[key]
                self._condition.notify_all()
            raise
        with self._condition:
            del self._starting[key]
            self._started_processes.append({'pid': slot.pid, 'start': slot.native.started,
                                            'desktop': slot.native.desktop.name, 'source_sha256': key[1]})
            self._condition.notify_all()
            if not self._closed and start.retire_reason is None:
                slot.leased = True
                self._slots[key] = slot
                return slot, False
            self._closing += 1
            closed = self._closed
        self._dispose(slot, 'close' if closed else start.retire_reason)
        raise BridgeError('NATIVE_POOL_CLOSED' if closed else 'NATIVE_POOL_RETIRED: invalidated during startup')

    def _acquire(self, key, reader):
        while True:
            if key[2] != _abi_key(self.executable, self.dll):
                raise BridgeError('NATIVE_POOL_ABI_CHANGED: obtain a pool for the current build')
            with ExitStack() as cleanup, self._condition:
                if self._closed:
                    raise BridgeError('NATIVE_POOL_CLOSED')
                if self._invalidate_path(key[0], 'source_changed', cleanup, except_key=key):
                    continue
                slot = self._slots.get(key)
                if key in self._starting or slot is not None and slot.leased:
                    self._condition.wait()
                    continue
                if slot is not None:
                    self._slots.move_to_end(key)
                    slot.leased = True
                elif len(self._slots) + self._in_flight_starts + self._closing >= self.max_workers:
                    idle = next((s for s in self._slots.values() if not s.leased), None)
                    if self._closing or idle is None:
                        self._condition.wait()
                    else:
                        reason = 'switch_file' if self.strategy == 'sticky' else 'capacity'
                        cleanup.callback(self._dispose, *self._detach(idle, reason))
                    continue
                else:
                    start = self._starting[key] = _Start()
            if slot is None:
                return self._finish_start(key, reader, start)
            try:
                reason = self._retire_reason(slot, from_idle=True)
            except BaseException:
                self._release(slot, 'failed_batch')
                raise
            if reason is None:
                return slot, True
            self._release(slot, reason)

    def _release(self, slot, reason, *, keep_checkpoint=False):
        with self._condition:
            if slot.retire_on_release and not reason:
                reason = slot.retire_reason
            if reason is None:
                slot.leased = False
                self._condition.notify_all()
                return
            self._detach(slot, reason)
        self._dispose(slot, reason, keep_checkpoint=keep_checkpoint)

    @contextmanager
    def _lease(self, key, reader, *, prewarm=False, edited=False):
        slot, reused = self._acquire(key, reader)
        try:
            yield slot, reused
            if not prewarm:
                slot.tasks += 1
            reason = 'edited_batch_reset' if edited else self._retire_reason(slot, from_idle=prewarm)
        except BaseException as exc:
            if edited:
                exc.add_note(f'Native edit checkpoint and diagnostics retained in {slot.path.parent}')
            self._release(slot, 'failed_batch', keep_checkpoint=edited)
            raise
        self._release(slot, reason)

    @contextmanager
    def _cold_lease(self):
        with self._condition:
            while not self._closed and self._active_oneshot >= self.max_workers:
                self._condition.wait()
            if self._closed:
                raise BridgeError('NATIVE_POOL_CLOSED')
            self._active_oneshot += 1
        try:
            yield
        finally:
            with self._condition:
                self._active_oneshot -= 1
                self._condition.notify_all()

    def prewarm(self, files):
        if self.strategy != 'warm_pool':
            raise BridgeError('NATIVE_POOL_STRATEGY: prewarm is for warm_pool')
        frozen = [self._source(item['file'], item['expected_sha256']) if isinstance(item, dict)
                  else self._source(item) for item in files]
        if len({key for key, _ in frozen}) > self.max_workers:
            raise BridgeError('NATIVE_POOL_LIMITS: prewarm batch exceeds file-bound worker capacity')
        receipt = []
        for key, reader in frozen:
            started = perf_counter()
            with self._lease(key, reader, prewarm=True) as (slot, reused):
                receipt.append({'pid': slot.pid, 'sha256': key[1], 'reused': reused,
                                'startup_ms': 1000 * (perf_counter() - started)})
        return receipt

    def inspect_warm(self, file, *, expected_sha256=None) -> dict:
        """Verify a clean file-bound buffer without creating a task or result file."""
        if self.strategy == 'oneshot':
            raise BridgeError('NATIVE_POOL_STRATEGY: inspect_warm requires a persistent worker')
        start = perf_counter()
        key, reader = self._source(file, expected_sha256)
        source, digest, abi = key
        with self._lease(key, reader) as (slot, reused):
            response = slot.native.ask('status')
            if response['active'] != len(reader.geom):
                raise BridgeError('NATIVE_COUNT_MISMATCH: reader and BAS60 disagree')
            try:
                blob = source.read_bytes()
            except FileNotFoundError as exc:
                raise BridgeError('STALE_DURING_NATIVE_READ') from exc
            if sha(blob) != digest:
                raise BridgeError('STALE_DURING_NATIVE_READ')
            result = {
                'mode': 'warm_pooled_x86', 'strategy': self.strategy, 'file': str(source),
                'sha256': digest, 'native_type': reader.shapeType,
                'active': response['active'], 'revision': response['revision'],
                'pid': slot.pid, 'desktop': slot.native.desktop.name, 'private_desktop': True,
                'dep_flags': 0, **slot.guard_status(), 'reused_session': reused,
                'abi_isolated': True, 'abi_fingerprint': sha(json.dumps(abi).encode('utf8')),
                'native_bounds': None, 'native_bounds_verified': False,
                'reader_bbox': [float(v) for v in reader.bbox] if reader.geom else None,
                'record_ids': native_ids(reader), 'source_preserved': True,
                'rss_mb': slot.rss_mb(), 'warnings': stale_attribute_headers(blob),
                'profile': 'mapgis-6.7-051118-bas60-v1',
                'scope': 'saved file status verified by warm pooled file-bound x86 worker; '
                         'fresh-process native_bounds requires native_file_info',
            }
        result['elapsed_ms'] = 1000 * (perf_counter() - start)
        return result

    def _run_cold(self, source, digest, reader, operations, folder):
        receipts = []
        current = source
        for index, (operation, params) in enumerate(operations):
            self._authorize_start()
            phase = folder / str(index)
            phase.mkdir()
            snapshot = phase / ('input' + source.suffix.lower())
            self._copy(current, snapshot, digest if current == source else file_sha256(current))
            kind = reader.shapeType
            if operation == 'inspect':
                host = _invoke(self.executable, self.dll, phase, kind, operation, guard_process=True)
                if host['active'] != len(reader.geom):
                    raise BridgeError('NATIVE_COUNT_MISMATCH')
            else:
                checked = backend._parameters(operation, params, reader, snapshot)
                (phase / 'updates.txt').write_text(backend._native_commands(operation, checked, snapshot), encoding='ascii')
                candidate = phase / ('result' + source.suffix.lower())
                host = _invoke(self.executable, self.dll, phase, kind, operation, candidate, guard_process=True)
                backend._validate(snapshot, candidate, operation, checked)
                _, reader, _ = read_native(candidate)
                current = candidate
            host.pop('log', None)
            receipts.append(host | {'operation': operation})
        return current, receipts

    def _run_buffer(self, slot, operations, reader):
        current, receipts = slot.path, []
        for operation, params in operations:
            if operation == 'inspect':
                response = slot.native.ask('status')
                if response['active'] != len(reader.geom):
                    raise BridgeError('NATIVE_COUNT_MISMATCH')
            else:
                checked = backend._parameters(operation, params, reader, current)
                token = uuid.uuid4().hex
                revision = slot.native.revision
                response = slot.native.ask(backend._native_opcode(operation), token, backend._native_commands(operation, checked, current))
                candidate = slot.path.parent / token / slot.path.name
                try:
                    receipt = read_checkpoint(candidate, token, revision + 1, slot.pid)
                except ValueError as exc:
                    raise BridgeError('WORKSPACE_INCOMPLETE_CHECKPOINT') from exc
                if response['revision'] != revision + 1:
                    raise BridgeError('WORKSPACE_INCOMPLETE_CHECKPOINT')
                backend._validate(current, candidate, operation, checked)
                _, reader, _ = read_native(candidate)
                if receipt['active'] != response['active'] or response['active'] != len(reader.geom):
                    raise BridgeError('NATIVE_COUNT_MISMATCH')
                current = candidate
            receipts.append({'pid': slot.pid, 'desktop': slot.native.desktop.name, 'private_desktop': True,
                             'dep_flags': 0, **slot.guard_status(), 'operation': operation,
                             'active': response['active'], 'revision': response['revision']})
        return current, receipts

    def run(self, file, operation='inspect', parameters=None, *, expected_sha256=None):
        return self.run_batch(file, [(operation, parameters or {})], expected_sha256=expected_sha256)

    def run_batch(self, file, operations, *, expected_sha256=None):
        allowed = WORKSPACE_OPERATIONS | {'inspect'} | ({'resave'} if self.strategy == 'oneshot' else set())
        operations = list(operations)
        if (not operations or any(op not in allowed or not isinstance(params, dict) or op == 'inspect' and params
                                  for op, params in operations)):
            raise BridgeError('NATIVE_POOL_OPERATION: use supported saved-file operations for this strategy')
        key, reader = self._source(file, expected_sha256)
        source, digest, _ = key
        start = perf_counter()
        folder = Path(tempfile.mkdtemp(prefix='task-', dir=self.work_dir))
        changed = any(op != 'inspect' for op, _ in operations)
        reused, rss = False, None
        output = folder / ('result' + source.suffix.lower())
        if self.strategy == 'oneshot':
            with self._cold_lease():
                current, receipts = self._run_cold(source, digest, reader, operations, folder)
                self._copy_result(source, digest, current, output)
        else:
            with self._lease(key, reader, edited=changed) as (slot, reused):
                current, receipts = self._run_buffer(slot, operations, reader)
                rss = slot.rss_mb()
                # The next lease or retirement may remove the private checkpoint.
                self._copy_result(source, digest, current, output)
        output_blob, final_reader, _ = read_native(output)
        bounds = [float(v) for v in final_reader.bbox] if final_reader.geom else None
        return {'strategy': self.strategy, 'pid': receipts[-1]['pid'], 'reused_session': reused,
                'workspace_cross_file_rebind': False, 'rss_mb': rss, 'elapsed_ms': 1000 * (perf_counter() - start),
                'output': str(output), 'sha256': sha(output_blob), 'source_sha256': digest,
                'bounds': bounds, 'active': len(final_reader.geom), 'record_ids': native_ids(final_reader),
                'crs': (final_reader.crs.to_wkt() if hasattr(final_reader.crs, 'to_wkt')
                        else (str(final_reader.crs) if final_reader.crs is not None else None)),
                'native': receipts}

    def close(self):
        with ExitStack() as cleanup, self._condition:
            self._closed = True
            self._condition.notify_all()
            while (self._active_oneshot or self._starting or self._closing
                   or any(slot.leased for slot in self._slots.values())):
                self._condition.wait()
            for slot in list(self._slots.values()):
                cleanup.callback(self._dispose, *self._detach(slot, 'close'))


WorkerPool = NativeWorkerPool

_MAX_WARM_POOLS = 16
_warm_lock = RLock()
_warm_pools: dict[tuple[Path, _AbiKey], NativeWorkerPool] = {}


def get_warm_pool(root: str | Path, *, max_workers: int = 2, max_tasks_per_worker: int = 100,
                  max_rss_mb: float = 256) -> NativeWorkerPool:
    """Share the first configured limits for each resolved project and certified build."""
    _check_limits(max_workers, max_tasks_per_worker, max_rss_mb)
    root = Path(root).resolve()
    # Certification and filesystem work never hold the cross-project registry lock.
    try:
        key = (root, _abi_key(*backend_configuration(root)))
    except BaseException:
        close_warm_pools(root)
        raise
    with ExitStack() as cleanup:
        with _warm_lock:
            for old in list(_warm_pools):
                if old[0] == root and old != key:
                    cleanup.callback(_warm_pools.pop(old).close)
            pool = _warm_pools.pop(key, None)
            if pool is not None and not pool._closed:
                _warm_pools[key] = pool  # Most recently used.
                return pool
        candidate = NativeWorkerPool(root, root / 'work' / 'native-warm-pool', max_workers=max_workers,
                                     max_tasks_per_worker=max_tasks_per_worker, max_rss_mb=max_rss_mb)
        if key[1] != candidate.abi_key:
            candidate.close()
            raise BridgeError('NATIVE_POOL_ABI_CHANGED: configuration changed during pool creation')
        with _warm_lock:
            pool = _warm_pools.pop(key, None)
            if pool is None or pool._closed:
                pool = candidate
            else:
                cleanup.callback(candidate.close)
            _warm_pools[key] = pool
            while len(_warm_pools) > _MAX_WARM_POOLS:
                cleanup.callback(_warm_pools.pop(next(iter(_warm_pools))).close)
            return pool


def retire_file_from_warm_pools(file: str | Path, reason: str = 'edited') -> int:
    with _warm_lock:
        pools = list(_warm_pools.values())
    return sum(pool.retire_path(file, reason) for pool in pools)


def close_warm_pools(root: str | Path | None = None) -> None:
    root = Path(root).resolve() if root is not None else None
    with ExitStack() as cleanup:
        with _warm_lock:
            for key in list(_warm_pools):
                if root is None or root == key[0]:
                    cleanup.callback(_warm_pools.pop(key).close)


atexit.register(close_warm_pools)
