"""Durable per-plan lease, append-only progress and verified checkpoint replay."""
from contextlib import contextmanager
import json
import os

from ..foundation import BridgeError, atomic_write_json
from ..response_codec import compact_json_bytes
from .cache import compute_cache_key
from .files import _basename, _digest, _read_json
from .models import parse_spec


def _journal_path(folder):
    path = folder / 'journal.jsonl'
    if path.resolve() != path or (os.path.lexists(path) and (not path.is_file() or path.stat().st_nlink != 1)):
        raise BridgeError('PLAN_PATH: expected a project-local journal')
    return path


def _append_journal(folder, entry):
    """Make this record durable before the controller advances the completed prefix."""
    with _journal_path(folder).open('ab') as stream:
        stream.write(compact_json_bytes(entry) + b'\n')
        stream.flush()
        os.fsync(stream.fileno())


@contextmanager
def _plan_lock(folder):
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / 'plan.lock').open('a+b') as stream:
        if stream.tell() == 0:
            stream.write(b'\0')
            stream.flush()
        stream.seek(0)
        try:
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise BridgeError('PLAN_BUSY: an active controller owns this plan') from exc
        yield  # Closing the descriptor releases the lease even if the controller fails.


def checkpoint(state, cache, folder):
    """Called under the publisher fence. A crash before unlink may leave an overlapping journal."""
    journal = _journal_path(folder)
    atomic_write_json(folder / 'cache_index.json', cache)
    atomic_write_json(folder / 'state.json', state)
    journal.unlink(missing_ok=True)


def load_checkpoint(engine, folder, plan_id):
    state = _read_json(folder / 'state.json')
    if (not isinstance(state, dict) or state.get('plan_id') != plan_id
            or _digest(state.get('spec')) != state.get('spec_sha256')
            or state.get('backend_version') != engine.backend_version):
        raise BridgeError('PLAN_CHECKPOINT_CORRUPT: state identity, specification or backend changed')
    spec = parse_spec(state['spec'])
    ordered, _ = engine._validate(spec, check_sources=False)
    keys = [node.id for node in ordered]
    completed = state.get('completed')
    if (spec.plan_id != plan_id or state.get('topological_order') != keys or not isinstance(completed, dict)
            or set(completed) != set(keys[:len(completed)])):
        raise BridgeError('PLAN_CHECKPOINT_CORRUPT: completed nodes must be a topological prefix')
    state['completed'] = {key: completed[key] for key in keys[:len(completed)]}
    return spec, ordered, state


def _entries(journal):
    with journal.open('rb') as stream:
        for line in stream:
            try:
                yield json.loads(line)
            except ValueError:
                if not line.endswith(b'\n'):
                    break  # Ignore only a torn final record.
                raise


def replay_journal(engine, folder, state, cache, ordered, context, checked):
    journal = _journal_path(folder)
    if not journal.exists():
        return
    completed = state['completed']
    positions = {node.id: i for i, node in enumerate(ordered)}
    previous = None
    try:
        for entry in _entries(journal):
            node_id = entry['node_id']
            index = positions[node_id]
            if (entry['spec_sha256'] != state['spec_sha256'] or index > len(completed)
                    or (previous is not None and index != previous + 1)):
                raise ValueError('journal is not a continuous prefix')
            previous = index
            node = ordered[index]
            inputs, _ = engine._resolve_metadata(node, state)
            key = compute_cache_key(node, inputs, context)
            outputs = entry['outputs']
            if (entry['cache_key'] != key or not engine._objects_valid(outputs, checked)
                    or not isinstance(entry['paths'], dict) or entry['paths'].keys() != outputs.keys()):
                raise ValueError('invalid journal checkpoint')
            if node_id in completed:
                prior = completed[node_id]
                if prior['cache_key'] != key or prior['outputs'] != outputs:
                    raise ValueError('journal conflicts with a sealed checkpoint')
            else:
                # Paths are derived again from verified objects under the current project root.
                base = folder / 'outputs' / node_id / key
                paths = {role: str(base / _basename(role) / _basename(obj['name']))
                         for role, obj in outputs.items()}
                completed[node_id] = {'cache_key': key, 'outputs': outputs, 'paths': paths}
            cache[key] = outputs
    except (KeyError, TypeError, ValueError) as exc:
        raise BridgeError('PLAN_CHECKPOINT_CORRUPT: invalid plan journal') from exc
