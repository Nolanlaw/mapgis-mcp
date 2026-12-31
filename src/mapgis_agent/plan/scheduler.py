"""Evaluate independent nodes in parallel and publish a single topological prefix."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace

from ..foundation import BridgeError
from .audit import AuditFailed, audit_summary
from .cache import compute_cache_key
from .graph import _topological_levels
from .journal import replay_journal
from .models import NodeContext


@dataclass(frozen=True)
class _Result:
    key: str
    outputs: dict
    hit: bool
    summary: dict | None


class PlanRun:
    """One controller owns the journal, cache index and state for one apply or resume."""

    def __init__(self, engine, spec, ordered, state, cache, folder, epoch, *, executor, workers):
        self.engine = engine
        self.spec = spec
        self.context = engine._context(spec)
        self.ordered = ordered
        self.state = state
        self.completed = state['completed']
        self.cache = cache
        self.checked = {}
        self.folder = folder
        self.epoch = epoch
        self.executor = executor
        self.workers = workers
        self.reused = []
        self.executed = []

    def _publish(self):
        self.engine._publish(self.state, self.cache, self.folder, self.epoch)

    def _interrupt(self, node_id, exc):
        interruption = {'node': node_id, 'code': type(exc).__name__}
        if isinstance(exc, AuditFailed):
            interruption.update(code='PLAN_AUDIT_FAILED', summary=exc.summary)
        self.state.update(status='INTERRUPTED', interruption=interruption)
        self._publish()

    def _restore_prefix(self):
        replay_journal(self.engine, self.folder, self.state, self.cache, self.ordered,
                       self.context, self.checked)
        rebuild_suffix = False
        for index, node in enumerate(self.ordered):
            if node.id not in self.completed:
                break
            entry = self.completed[node.id]
            key, outputs = entry['cache_key'], entry['outputs']
            if not self.engine._objects_valid(outputs, self.checked):
                raise BridgeError('PLAN_CHECKPOINT_CORRUPT: restore a completed CAS object before resuming')
            self.cache.setdefault(key, outputs)
            # A receipt-only PREPARED node and all its consumers need rebuilding.
            if rebuild_suffix or self.engine._unpublished(node, outputs):
                rebuild_suffix = True
                del self.completed[node.id]
                continue
            inputs, _ = self.engine._resolve_metadata(node, self.state)
            if key != compute_cache_key(node, inputs, self.context):
                raise BridgeError('PLAN_CHECKPOINT_CORRUPT: completed node fingerprint changed')
            try:
                summary = audit_summary(node, outputs, self.engine.store)
            except AuditFailed as exc:
                # A legacy COMPLETE checkpoint can include the failed audit and its consumers.
                for invalid in self.ordered[index:]:
                    self.completed.pop(invalid.id, None)
                self.cache.pop(key, None)
                self._interrupt(node.id, exc)
                raise
            if summary is not None:
                entry['summary'] = summary
            entry['paths'] = self.engine._visible(self.folder, node, key, outputs)
            self.reused.append(node.id)

    def _execute_miss(self, task):
        # Workers may stage run files and immutable CAS objects, never plan state.
        node, metadata, key, pending = task
        try:
            inputs = self.engine._resolve(node, metadata, self.folder)
            ctx = NodeContext(self.spec, self.folder / 'runs' / node.id / key, self.engine.root, key, self.epoch)
            if ctx.directory.resolve() != ctx.directory:
                raise BridgeError('PLAN_PATH: run directory must be project-local')
            ctx.directory.mkdir(parents=True, exist_ok=True)
            data = self.executor(node, inputs, ctx) if self.executor is not None else None
            if data is None:
                data = self.engine._execute(node, inputs, ctx)
            outputs = self.engine._install(node, data, ctx, supersedes_preview=pending)
            summary = audit_summary(node, outputs, self.engine.store)
            return node.id, _Result(key, outputs, False, summary)
        except Exception as exc:
            return node.id, exc

    def _execute_misses(self, misses, results):
        # Release the preflight lock before invoking any transactional operation.
        self.engine._check_epoch(self.epoch)
        parallel = [task for task in misses if task[0].effect.exclusive_session is None]
        if self.workers > 1 and len(parallel) > 1:
            with ThreadPoolExecutor(max_workers=min(self.workers, len(parallel)),
                                    thread_name_prefix='mapgis-plan') as pool:
                results.update(pool.map(self._execute_miss, parallel))
        # No exclusive session overlaps a worker or another session.
        for task in misses:
            node_id = task[0].id
            if node_id not in results:
                _, results[node_id] = self._execute_miss(task)
            if isinstance(results[node_id], Exception):
                break

    def _evaluate_level(self, nodes):
        results, misses, aliases = {}, {}, {}
        for node in nodes:
            try:
                metadata = self.engine._resolve_metadata(node, self.state)
                key = compute_cache_key(node, metadata[0], self.context)
                if key in misses:
                    aliases[node.id] = misses[key][0].id
                    continue
                outputs = self.cache.get(key)
                valid = self.engine._objects_valid(outputs, self.checked)
                pending = valid and self.engine._unpublished(node, outputs)
                if valid and not pending:
                    summary = audit_summary(node, outputs, self.engine.store)
                    results[node.id] = _Result(key, outputs, True, summary)
                else:
                    misses[key] = (node, metadata, key, pending)
            except Exception as exc:
                if isinstance(exc, AuditFailed):
                    self.cache.pop(key, None)
                results[node.id] = exc
                break
        if misses:
            self._execute_misses(misses.values(), results)
        for alias, producer in aliases.items():
            if isinstance(original := results.get(producer), _Result):
                results[alias] = replace(original, hit=True)
        return results

    def _commit(self, node, result):
        if isinstance(result, Exception):
            raise result
        key, outputs = result.key, result.outputs
        paths = self.engine._visible(self.folder, node, key, outputs)
        entry = {'cache_key': key, 'outputs': outputs, 'paths': paths}
        if result.summary is not None:
            entry['summary'] = result.summary
        self.engine._append_journal(self.folder, {'spec_sha256': self.state['spec_sha256'],
                                                  'node_id': node.id, **entry})
        self.completed[node.id] = entry
        self.cache[key] = outputs
        (self.reused if result.hit else self.executed).append(node.id)
        if len(self.completed) % 16 == 0 and len(self.completed) < len(self.ordered):
            self.engine._checkpoint(self.state, self.cache, self.folder)

    def _run_level(self, nodes):
        current = nodes[0].id
        try:
            results = self._evaluate_level(nodes)
            # Wait for every worker before acquiring the publication lock.
            with self.engine._fence(self.epoch):
                for node in nodes:
                    current = node.id
                    self._commit(node, results[current])
        except Exception as exc:
            self._interrupt(current, exc)
            raise

    def run(self, *, resuming, fault=None):
        self.state.update(status='RUNNING', interruption=None, publisher_epoch=self.epoch)
        if resuming:
            self._restore_prefix()
        self._publish()
        remaining = self.ordered[len(self.completed):]
        levels = _topological_levels(self.ordered) if self.workers > 1 else ([node] for node in remaining)
        for level in levels:
            nodes = [node for node in level if node.id not in self.completed]
            stop = next((i for i, node in enumerate(nodes) if node.id == fault), None)
            if active := nodes[:stop]:
                self._run_level(active)
            if stop is not None:
                self.state.update(status='INTERRUPTED', interruption={'node': fault, 'code': 'FAULT_INJECTED'})
                break
        else:
            self.state['status'] = 'COMPLETE'
        self._publish()
        return self.state | {'executed_nodes': self.executed, 'reused_nodes': self.reused, 'resumed': resuming}
