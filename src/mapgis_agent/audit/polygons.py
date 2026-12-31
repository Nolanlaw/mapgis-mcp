"""Region diagnostics, including native derived measurements."""
import math

import numpy as np
import shapely

from .layers import _coords, _intersecting_pairs, _topology, _finding
from .metrics import AREA_FIELDS, LENGTH_FIELDS


def _derived_findings(layer, selected, areas, lengths):
    fields = zip(layer.snapshot.attr_columns, layer.snapshot._attribute_arrays, strict=True)
    stale = []
    positive_area = np.isfinite(areas) & (areas > 0)
    for name, values in fields:
        key = name.upper()
        if key not in AREA_FIELDS | LENGTH_FIELDS or values.dtype.kind not in 'iuf':
            continue
        actual = areas if key in AREA_FIELDS else lengths
        saved = values[selected]
        delta = np.abs(saved - actual)
        mask = (positive_area & np.isfinite(saved) & (saved != 0) & np.isfinite(actual)
                & (delta > 1e-4) & (delta > .02 * np.maximum(actual, 1e-9)))
        for i in np.flatnonzero(mask):
            row = selected[i]
            stale.append((row, _finding(
                'DRC_DERIVED_ATTRIBUTE_STALE', 'attributes', 'ERROR',
                f'{name} differs from the polygon measurement by more than 2%.',
                'Recompute the derived field from the saved feature in map units.',
                layer, [layer.ids[row]], _coords(layer.geometries[row]), field=name,
                stored_value=float(saved[i]), geometry_value=float(actual[i]),
                relative_error=float(delta[i] / max(actual[i], 1e-9)))))
    return [item for _, item in sorted(stale, key=lambda pair: pair[0])]


def _polygon_findings(layer, area_limit, compactness, overlap_tolerance, tree, rows, valid):
    polys, ids = layer.array, layer.ids
    selected = np.flatnonzero(valid) if rows is None else rows[valid[rows]]
    areas, lengths = shapely.area(polys[selected]), shapely.length(polys[selected])
    derived = _derived_findings(layer, selected, areas, lengths)
    small = np.flatnonzero((areas < area_limit) & (lengths > 0))
    slivers = selected[small[4 * math.pi * areas[small] / lengths[small]**2 < compactness]]

    left, right = _intersecting_pairs(tree, polys, rows)
    keep = valid[left] & valid[right]
    left, right = left[keep], right[keep]
    # Interior dimension 2 includes containment and coincident polygons.
    interior = shapely.relate_pattern(polys[left], polys[right], '2********')
    left, right = left[interior], right[interior]
    overlaps = shapely.intersection(polys[left], polys[right])
    report = shapely.area(overlaps) > overlap_tolerance
    # Merge only findings, preserving the per-record sliver before its overlaps.
    events = [(i, -1, polys[i]) for i in slivers]
    events.extend(zip(left[report], right[report], overlaps[report]))
    # Keep record order stable when a dirty subset merges into a clean baseline.
    stale = iter(derived)
    finding = next(stale, None)
    for i, j, geom in sorted(events):
        while finding and finding['record_ids'][0] <= ids[i]:
            yield finding
            finding = next(stale, None)
        if j == -1:
            yield _topology('DRC_SLIVER', 'WARNING', 'Polygon meets both sliver thresholds.',
                            'Review the narrow polygon against the geologic source.', layer, [ids[i]], _coords(geom))
        else:
            yield _topology('DRC_POLYGON_OVERLAP', 'ERROR', 'Polygon interiors overlap.',
                            'Resolve duplicate or crossing boundaries.', layer, [ids[i], ids[j]], _coords(geom))

    if finding:
        yield finding
    yield from stale
