"""Read-only extraction of selected ledger events and saved plan checkpoints."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3

from ..foundation import BridgeError, validate_request_id


def _request_events(root, identities):
    if not identities:
        return []
    identities = list(dict.fromkeys(validate_request_id(value) for value in identities))
    path = root / 'evidence/commands.sqlite3'
    if not path.is_file():
        raise BridgeError('FDR_REQUEST_MISSING: no command ledger in the project')
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
        events = {}
        for request in identities:
            row = db.execute("SELECT state, json_extract(receipt, '$.kind'), "
                             "json_extract(receipt, '$.candidate_sha256') FROM commands WHERE id=?", (request,)).fetchone()
            if row is None:
                raise BridgeError('FDR_REQUEST_MISSING: unknown selected request')
            events[request] = {'event': 'command_checkpoint', 'request_id': request, 'state': row[0],
                               'kind': row[1], 'sha256': row[2]}
        return list(events.values())


def _read_plan(root, plan_id):
    if plan_id is None:
        return None
    from .files import _digest, plan_folder

    folder = plan_folder(root / 'work' / 'plans', plan_id)
    path = folder / 'state.json'
    if not path.is_file():
        raise BridgeError('PLAN_MISSING')
    state = json.loads(path.read_text(encoding='utf-8'))
    if state['plan_id'] != plan_id or _digest(state['spec']) != state['spec_sha256']:
        raise BridgeError('PLAN_CHECKPOINT_CORRUPT')
    return state


def _plan_members(state, mode):
    if state is None:
        return None, [], []
    common = {key: state[key] for key in ('plan_id', 'schema_version', 'backend_version', 'spec_sha256')}
    inputs, events = [], []
    spec_nodes = {node['id']: node for node in state['spec']['nodes']}
    outputs = state['completed']
    for node_id in state['topological_order']:
        entry = outputs.get(node_id)
        if entry is not None:
            events.append({'event': 'node_checkpoint', 'node': node_id, 'cache_key': entry['cache_key'],
                           'output_sha256': {k: v['sha256'] for k, v in entry['outputs'].items()}})
        for index, item in enumerate(spec_nodes[node_id]['inputs']):
            source = state['sources'].get(item['source_file']) if item['source_file'] else None
            if item['from_node'] in outputs:
                source = outputs[item['from_node']]['outputs'].get(item['output_key'])
            inputs.append({'node': node_id, 'index': index, **item,
                           'sha256': source['sha256'] if source else item['expected_sha256']})
    if state.get('interruption'):
        events.append({'event': 'plan_interrupted', **state['interruption']})
    if mode == 'checkpoint_recovery':
        redacted_completed = {
            node_id: {
                'cache_key': entry['cache_key'],
                'outputs': {
                    out_key: {
                        'name': f'{out_key}{Path(meta["name"]).suffix}' if isinstance(meta.get('name'), str) else out_key,
                        'sha256': meta['sha256'],
                        'bytes': meta['bytes'],
                    }
                    for out_key, meta in entry.get('outputs', {}).items()
                },
                'paths': entry.get('paths', {}),
            }
            for node_id, entry in state['completed'].items()
        }
        return (common | {key: state[key] for key in ('status', 'publisher_epoch', 'topological_order', 'interruption')}
                | {'completed': redacted_completed}), inputs, events
    return common | {'spec': state['spec'], 'topological_order': state['topological_order'],
                     'required_backends_and_inputs': True}, inputs, events
