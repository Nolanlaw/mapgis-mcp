"""Merge dirty-region diagnostics and reuse unaffected audit state."""
from bisect import bisect_left
from dataclasses import dataclass

import numpy as np
import shapely
from shapely import STRtree

from .accounting import _layer_ledger
from .cache import _DRC_LAYER_CACHE, _remember
from .changes import _edit_boxes, _nearby, _positions
from .layers import _coords, _geometry_issues
from .lines import _line_findings
from .polygons import _polygon_findings
from .wp_graph import _WPState, _audit_arcs


@dataclass(frozen=True)
class _LayerAudit:
    tree: STRtree
    empty: np.ndarray
    valid: np.ndarray
    issues: list
    events: list
    arc_findings: list
    wp: _WPState | None
    ledger: tuple
    areas: np.ndarray | None


def _audit_key(layer, params):
    role = layer.role if isinstance(layer.role, str) else None
    return layer.digest, (layer.kind, role, *params)


def _event_order(item):
    ids = item['record_ids']
    # Native IDs are monotonically increasing. Dangles precede all line
    # pairs; a polygon sliver immediately precedes overlaps of that polygon.
    return (item['rule_id'] != 'DRC_DANGLE', ids[0], ids[1] if len(ids) > 1 else -1)


def _merge(clean_source, dirty, additions):
    if not dirty:
        return clean_source
    disjoint = dirty.isdisjoint
    clean = [item for item in clean_source if disjoint(item['record_ids'])]
    if not additions:
        return clean
    if len(additions) * 12 > len(clean):
        clean.extend(additions)
        clean.sort(key=_event_order)
        return clean
    # Both streams are already ordered. Skip unchanged runs with binary
    # search instead of allocating sort keys for thousands of retained rows.
    merged, start = [], 0
    for item in additions:
        key = _event_order(item)
        if start < len(clean) and key > _event_order(clean[start]):
            stop = bisect_left(clean, key, lo=start, key=_event_order)
            merged.extend(clean[start:stop])
            start = stop
        merged.append(item)
    merged.extend(clean[start:])
    return merged


def _public_findings(items, layer, label_file=None):
    # The same bytes can be audited at a new path. Never give a client
    # references to lists or dictionaries retained by the baseline.
    path = str(layer.path)
    for item in items:
        row = item.copy()
        row['file'] = path
        row['record_ids'] = item['record_ids'].copy()
        if item['coords'] is not None:
            row['coords'] = item['coords'].copy()
        if 'label_record_ids' in item:
            row['label_record_ids'] = item['label_record_ids'].copy()
            row['label_file'] = str(label_file)
        yield row


def _remap(array, old, new):
    if old.ids == new.ids:
        return array.copy()
    index = old.snapshot.id_to_row
    return np.asarray([array[index[r]] if r in index else 0 for r in new.ids], dtype=array.dtype)


def _audit_layer(layer, params, old=None, baseline=None, changes=None):
    tolerance, area_limit, compactness, overlap = params
    tree = STRtree(layer.array)
    rows = dirty = None
    if baseline is None:
        empty, valid = layer.geometry_masks
    else:
        dirty = changes.all_ids
        boxes = _edit_boxes(old, layer, dirty, tolerance)
        dirty.update(_nearby(baseline.tree, old.ids, boxes))
        dirty.update(_nearby(tree, layer.ids, boxes))
        rows = _positions(layer, dirty)
        empty = _remap(baseline.empty, old, layer)
        valid = _remap(baseline.valid, old, layer)
        empty[rows] = shapely.is_empty(layer.array[rows])
        valid[rows] = shapely.is_valid(layer.array[rows])
    issues = list(_geometry_issues(layer, rows, empty, valid))
    events, arc_findings, wp, areas = [], [], None, None
    if layer.kind == 'LINE':
        events = list(_line_findings(layer, tolerance, tree, rows))
    elif layer.kind == 'POLYGON':
        keep = valid & ~empty
        polygon_tree = tree if keep.all() else STRtree(np.where(keep, layer.array, None))
        events = list(_polygon_findings(layer, area_limit, compactness, overlap, polygon_tree, rows, keep))
        selected = np.flatnonzero(keep)
        location = _coords(layer.geometries[selected[0]]) if len(selected) else None
        arc_findings, wp = _audit_arcs(layer, location, old, baseline.wp if baseline else None)
        if baseline is None:
            areas = shapely.area(layer.array)
        else:
            areas = _remap(baseline.areas, old, layer)
            areas[rows] = shapely.area(layer.array[rows])
    if baseline is not None:
        issues = _merge(baseline.issues, dirty, issues)
        events = _merge(baseline.events, dirty, events)
    if baseline is not None and changes.coverage_unchanged:
        ledger = (float(areas.sum()) if areas is not None else 0, *baseline.ledger[1:])
    else:
        ledger = _layer_ledger(layer, areas)
    result = _LayerAudit(tree, empty, valid, issues, events, arc_findings, wp, ledger, areas)
    cost = (layer.snapshot.estimated_bytes + len(layer.ids) * 192
            + 1024 * (len(issues) + len(events) + len(arc_findings)))
    if wp is not None:
        cost += len(wp.graph.arc_points) * 2048
    return _remember(_DRC_LAYER_CACHE, _audit_key(layer, params), result, cost)
