"""Plan predictions and change reasons. Neither operation publishes state."""
from ..foundation import BridgeError
from .cache import compute_cache_key
from .files import _digest, _read_json
from .models import ResolvedInput, parse_spec


def preview(engine, spec):
    ordered, source = engine._validate(spec, check_sources=True)
    folder = engine._folder(spec.plan_id)
    cache = _read_json(folder / 'cache_index.json', {})
    predicted, keyed, checked = {}, {}, {}
    context = engine._context(spec)
    for node in ordered:
        resolved, deferred = [], []
        for item in node.inputs:
            if item.source_file:
                obj = source[item.source_file]
            else:
                outputs = predicted[item.from_node]
                obj = outputs.get(item.output_key) if outputs is not None else None
                if outputs is not None and obj is None:
                    raise BridgeError(f'PLAN_OUTPUT_KEY: {item.from_node}.{item.output_key} is missing')
            if obj is not None and item.expected_sha256 is not None and obj['sha256'] != item.expected_sha256:
                raise BridgeError('STALE_SOURCE: a planned input digest differs from its producer')
            digest = (obj or {}).get('sha256') or item.expected_sha256
            if digest is None:
                deferred.append(item.from_node)
                digest = _digest((keyed[item.from_node]['cache_key'], item.output_key))
            resolved.append(ResolvedInput(item.role, digest, item.output_key,
                                          sidecar_sha256=(obj or {}).get('sidecar', {}).get('sha256')))
        key = compute_cache_key(node, resolved, context)
        outputs = cache.get(key)
        hit = not deferred and engine._objects_valid(outputs, checked) and not engine._unpublished(node, outputs)
        predicted[node.id] = outputs if hit else None
        keyed[node.id] = {'id': node.id, 'op': node.op, 'cache_key': key, 'cache_hit': hit,
                          'deferred_inputs': list(dict.fromkeys(deferred))}
    return list(keyed.values()), source


def compare(spec, prediction, previous_state_or_spec):
    current = {node.id: node for node in spec.nodes}
    previous = previous_state_or_spec
    if isinstance(previous, dict) and 'completed' in previous:
        old_spec = parse_spec(previous['spec'])
        old_keys = {key: row['cache_key'] for key, row in previous['completed'].items()}
    else:
        old_spec = parse_spec(previous)
        old_keys = {}  # The earlier spec can outlive its original source bytes.
    old_nodes = {node.id: node for node in old_spec.nodes}
    context_fields = ('crs', 'unit', 'scale', 'seed', 'slib_sha256')
    context_changes = [f'plan.{field} changed' for field in context_fields
                       if getattr(spec, field) != getattr(old_spec, field)]
    reasons, cached, recompute, added = {}, [], [], []
    for row in prediction:
        key = row['id']
        new_node, old_node = current[key], old_nodes.get(key)
        why = list(context_changes)
        if old_node is None:
            added.append(key)
            reasons[key] = ['node added']
            continue
        for field in ('op', 'inputs', 'params'):
            if getattr(new_node, field) != getattr(old_node, field):
                why.append(f'{field} changed')
        for item in new_node.inputs:
            if item.from_node in reasons:
                why.extend(f'{item.from_node}: {reason}' for reason in reasons[item.from_node])
        if key in old_keys and old_keys[key] != row['cache_key'] and not why:
            why.append('resolved input, backend version or cache key changed')
        if row['cache_hit'] and not why:
            cached.append(key)
        else:
            recompute.append(key)
            reasons[key] = list(dict.fromkeys(why or ['verified cache object unavailable']))
    removed = [node.id for node in old_spec.nodes if node.id not in current]
    return {'unchanged_cached': cached, 'recompute_required': recompute,
            'added': added, 'removed': removed, 'reasons': reasons | {key: ['node removed'] for key in removed}}
