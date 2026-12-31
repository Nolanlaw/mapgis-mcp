"""MapPlan controller. Coordinate each plan lease with the project's SQLite publisher."""
from __future__ import annotations

from contextlib import closing, contextmanager
from pathlib import Path
import sqlite3
from threading import Lock

from ..foundation import BridgeError
from ..ledger.sqlite_ledger import SQLiteLedger, ensure_ledger_db
from .cache import PlanCache
from .executor import execute
from .files import _digest, _members, _read_json, plan_folder
from .graph import _worker_count
from .journal import _journal_path, _plan_lock, checkpoint, load_checkpoint, replay_journal
from .models import VERSION, parse_spec
from .mpj_import import import_mpj
from .preview import compare, preview
from .scheduler import PlanRun
from .validation import validate


class PlanEngine(PlanCache):
    def __init__(self, root, *, backend_version, operation_runner, append_journal):
        self.root = Path(root).resolve()
        self.directory = self.root / 'work' / 'plans'
        super().__init__(self.directory)
        self.backend_version = backend_version
        self.operation_runner = operation_runner
        self._runner_lock = Lock()
        self._append_journal = append_journal

    def _folder(self, plan_id):
        return plan_folder(self.directory, plan_id)

    def _context(self, spec):
        return {**spec.model_dump(mode='json', exclude={'nodes', 'description'}),
                'backend_version': self.backend_version}

    @contextmanager
    def _fence(self, expected):
        db_path = ensure_ledger_db(self.root / 'evidence' / 'commands.sqlite3')
        with closing(sqlite3.connect(db_path, timeout=15, isolation_level=None)) as db:
            db.row_factory = sqlite3.Row
            # Hold the same write lock as advance_epoch through the atomic publication.
            db.execute('BEGIN IMMEDIATE')
            try:
                epoch = SQLiteLedger._epoch(db)
                if expected is not None and (type(expected) is not int or expected != epoch):
                    raise BridgeError(f'STALE_PUBLISHER_EPOCH: active epoch is {epoch}')
                yield epoch
            finally:
                db.rollback()

    def _check_epoch(self, expected):
        """Short preflight only. Every publication takes and checks the lock again."""
        with self._fence(expected) as epoch:
            return epoch

    def _validate(self, spec, *, check_sources):
        return validate(self.root, spec, check_sources=check_sources)

    def _preview(self, spec):
        return preview(self, spec)

    def plan(self, spec):
        spec = parse_spec(spec)
        nodes, _ = self._preview(spec)
        return {'plan_id': spec.plan_id, 'schema_version': VERSION, 'nodes': nodes,
                'topological_order': [node['id'] for node in nodes]}

    def diff(self, current_spec, previous_state_or_spec):
        spec = parse_spec(current_spec)
        prediction = self.plan(spec)['nodes']
        return compare(spec, prediction, previous_state_or_spec)

    def _operations(self):
        with self._runner_lock:
            if self.operation_runner is None:
                from ..registry.lazy_tools import _Operations
                self.operation_runner = _Operations(None, self.root)
            return self.operation_runner

    def _execute(self, node, inputs, ctx):
        return execute(node, inputs, ctx, self._operations)

    def import_mpj(self, mpj_path):
        return import_mpj(self.root, mpj_path)

    _checkpoint = staticmethod(checkpoint)

    def _publish(self, state, cache, folder, epoch):
        with self._fence(epoch):
            self._checkpoint(state, cache, folder)

    def apply(self, spec, *, executor=None, fault_inject_node=None, expected_epoch=None,
              max_workers: int | None = None):
        workers = _worker_count(max_workers, executor, fault_inject_node)
        spec = parse_spec(spec)
        ordered, sources = self._validate(spec, check_sources=True)
        if fault_inject_node is not None and fault_inject_node not in {node.id for node in ordered}:
            raise BridgeError('PLAN_UNKNOWN_NODE: fault injection requires an existing node')
        folder = self._folder(spec.plan_id)
        with _plan_lock(folder):
            epoch = self._check_epoch(expected_epoch)
            for obj in sources.values():
                for member in _members(obj):
                    self.store.put(member['path'], expected_digest=member['sha256'])
            data = spec.model_dump(mode='json')
            state = {'schema_version': VERSION, 'plan_id': spec.plan_id, 'spec': data, 'spec_sha256': _digest(data),
                     'topological_order': [node.id for node in ordered], 'completed': {}, 'sources': sources,
                     'backend_version': self.backend_version, 'publisher_epoch': epoch}
            cache = _read_json(folder / 'cache_index.json', {})
            if _journal_path(folder).exists():
                # A new apply may follow a crashed run, even with an edited spec. Seal its
                # verified cache entries before replacing the old state with a fresh plan.
                old_spec, old_order, prior = load_checkpoint(self, folder, spec.plan_id)
                replay_journal(self, folder, prior, cache, old_order, self._context(old_spec), {})
                prior.update(status='RUNNING', publisher_epoch=epoch)
                self._publish(prior, cache, folder, epoch)
            run = PlanRun(self, spec, ordered, state, cache, folder, epoch, executor=executor, workers=workers)
            return run.run(resuming=False, fault=fault_inject_node)

    def resume(self, plan_id, *, executor=None, expected_epoch=None, max_workers: int | None = None):
        workers = _worker_count(max_workers, executor, None)
        folder = self._folder(plan_id)
        if not (folder / 'state.json').is_file():
            raise BridgeError('PLAN_MISSING')
        with _plan_lock(folder):
            spec, ordered, state = load_checkpoint(self, folder, plan_id)
            epoch = self._check_epoch(expected_epoch if expected_epoch is not None else state['publisher_epoch'])
            cache = _read_json(folder / 'cache_index.json', {})
            run = PlanRun(self, spec, ordered, state, cache, folder, epoch, executor=executor, workers=workers)
            return run.run(resuming=True)
