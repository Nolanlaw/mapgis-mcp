"""Native line endpoints, crossings, overlaps and role exceptions."""
import numpy as np
import shapely
from shapely import STRtree

from .layers import _coords, _intersecting_pairs, _topology


def _line_roles(layer):
    data = getattr(getattr(layer, 'reader', None), 'data', None)
    key = next((k for k in getattr(data, 'columns', ()) if str(k).casefold() == 'role'), None)
    if key is None:
        role = getattr(layer, 'role', None)
        return np.full(len(layer.ids), role.strip().casefold() if isinstance(role, str) else None, dtype=object)
    return np.asarray([v.strip().casefold() if isinstance(v, str) else None
                       for v in data[key].tolist()], dtype=object)


def _separated_segment_ends(coords):
    """Prove endpoint-only adjacency when straight segments have disjoint open projections."""
    if not np.isfinite(coords).all():
        return None
    starts = np.arange(0, len(coords), 2)
    for axis in coords.T:
        a, b = axis[::2], axis[1::2]
        if np.any(a == b):
            continue  # A constant projection could hide an interior contact.
        lower = starts + (a > b)
        lower = lower[np.argsort(axis[lower])]
        upper = lower[:-1] ^ 1  # The other endpoint of each two-vertex segment.
        if np.any(axis[upper] > axis[lower[1:]]):
            continue
        shared = np.all(coords[upper] == coords[lower[1:]], axis=1)
        connected = np.zeros(len(coords), dtype=bool)
        connected[upper] = connected[lower[1:]] = shared
        return connected
    return None


def _line_findings(layer, tolerance, tree=None, rows=None):
    # A native WL has exactly one LineString per active physical record.
    lines = layer.array
    if not len(lines):
        return
    if tree is None:
        tree = STRtree(lines)
    selected = np.arange(len(lines)) if rows is None else rows
    counts = shapely.get_num_coordinates(lines[selected])
    keep = counts > 0
    selected, counts = selected[keep], counts[keep]
    if not len(selected):
        return
    subset = lines[selected]
    roles, ids = _line_roles(layer), layer.ids
    coords = shapely.get_coordinates(subset)
    if np.all(counts == 2):
        known = _separated_segment_ends(coords) if rows is None else None
    else:
        stops = counts.cumsum()
        coords = coords[np.column_stack((stops - counts, stops - 1)).ravel()]
        known = None

    check = ~(shapely.is_closed(subset) | np.isin(roles[selected], ('fault', 'annotation', 'protected')))
    pending = np.repeat(check, 2)
    if known is not None:
        pending &= ~known
    ends = np.flatnonzero(pending)
    if len(ends):
        part_index = selected[ends // 2]
        endpoints = shapely.points(coords[ends])
        q_idx, t_idx = tree.query(endpoints, predicate='dwithin', distance=tolerance)
        connected = np.zeros(len(ends), dtype=bool)
        connected[q_idx[t_idx != part_index[q_idx]]] = True
        dangling = ends[~connected]
        positions = coords[dangling]
        finite = np.isfinite(positions).all(axis=1)
        for i, xy, ok in zip(selected[dangling // 2], positions.tolist(), finite):
            yield _topology('DRC_DANGLE', 'WARNING', 'Line end has no connection within the snap tolerance.',
                            'Snap to the intended node or document an intentional end.', layer, [ids[i]],
                            xy if ok else None)

    if known is not None:
        return
    left, right = _intersecting_pairs(tree, lines, rows)
    valid_endpoint_touch = shapely.relate_pattern(lines[left], lines[right], 'FF*F0****')
    left, right = left[~valid_endpoint_touch], right[~valid_endpoint_touch]
    for index in np.lexsort((right, left)):
        i, j = left[index], right[index]
        pair = {roles[i], roles[j]}
        if 'annotation' in pair:
            continue
        exempt = 'protected' in pair or ('contour' in pair and bool(pair & {'fault', 'dyke'}))
        severity = 'WARNING' if exempt else 'ERROR'
        record_ids = [ids[i], ids[j]]
        first, second = lines[i], lines[j]
        if first.crosses(second):
            yield _topology('DRC_LINE_CROSSING', severity, 'Distinct lines cross without a shared node.',
                            'Split both lines at the crossing or document the intended crossing.',
                            layer, record_ids, _coords(first.intersection(second)))
            continue
        inter = first.intersection(second)
        if inter.length > 0:
            yield _topology('DRC_LINE_OVERLAP', severity, 'Distinct lines share a segment.',
                            'Resolve duplicate or overlapping line segments.', layer, record_ids, _coords(inter))
        else:
            # A closed line has no boundary in DE-9IM, even at its first vertex.
            if pair & {'fault', 'contour', 'dyke', 'protected'}:
                severity = 'WARNING'
            yield _topology('DRC_UNNODED_JUNCTION', severity, 'A line junction is missing a shared node.',
                            'Split the through line or ring at the junction.', layer, record_ids, _coords(inter))
