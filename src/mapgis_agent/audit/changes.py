"""Physical row changes and spatial invalidation ranges."""
from dataclasses import dataclass

import numpy as np
import pandas as pd
import shapely

from .rules import LVS_FIELDS


@dataclass(frozen=True)
class _Changes:
    added_ids: set
    removed_ids: set
    modified_ids: set
    hints: set
    coverage_unchanged: bool

    @property
    def all_ids(self):
        return self.added_ids | self.removed_ids | self.modified_ids | self.hints


def _changes(old, new, hints):
    """Align by physical slots. Neither an attribute named ID nor a hint is authoritative."""
    a, b = old.snapshot, new.snapshot
    same_order = a.ids == b.ids
    added = set() if same_order else b.id_to_row.keys() - a.id_to_row.keys()
    removed = set() if same_order else a.id_to_row.keys() - b.id_to_row.keys()
    common = a.ids if same_order else tuple(r for r in a.ids if r in b.id_to_row)
    modified = set()
    coverage_unchanged = same_order and a.attr_columns == b.attr_columns
    if old.kind == 'LINE' and old.role != new.role and 'role' not in {k.casefold() for k in a.attr_columns}:
        modified.update(common)
    if a.attr_columns != b.attr_columns:
        modified.update(common)
    elif a.blob_sha256 != b.blob_sha256:
        if same_order:
            modified.update(rid for rid, x, y in zip(common, a.wkb_tuple, b.wkb_tuple) if x != y)
            old_rows = new_rows = slice(None)
        else:
            modified.update(r for r in common if a.row_wkb(a.id_to_row[r]) != b.row_wkb(b.id_to_row[r]))
            old_rows = [a.id_to_row[r] for r in common]
            new_rows = [b.id_to_row[r] for r in common]
        for column, left, right in zip(a.attr_columns, a._attribute_arrays, b._attribute_arrays):
            if ((left.dtype.kind == 'b') != (right.dtype.kind == 'b')
                    or (column.upper() in LVS_FIELDS and left.dtype != right.dtype)):
                modified.update(common)
                coverage_unchanged = False
                break
            x, y = left[old_rows], right[new_rows]
            equal = x == y
            if not equal.all():
                equal |= pd.isna(x) & pd.isna(y)
                modified.update(common[i] for i in np.flatnonzero(~equal))
            if coverage_unchanged:
                if left.dtype != right.dtype:
                    coverage_unchanged = False
                elif left.dtype.kind == 'f':
                    coverage_unchanged = np.array_equal(np.isfinite(x), np.isfinite(y))
                elif left.dtype.kind not in 'iubMm' and not equal.all():
                    coverage_unchanged = False
    supplied = set()
    for layer in (old, new):
        for key in (str(layer.path), layer.path.name, layer.digest, layer.role):
            if isinstance(key, str):
                supplied.update(hints.get(key, ()))
    return _Changes(added, removed, modified, supplied, coverage_unchanged)


def _positions(layer, ids):
    index = layer.snapshot.id_to_row
    return np.asarray(sorted(index[r] for r in ids if r in index), dtype=np.intp)


def _edit_boxes(old, new, changed, tolerance):
    # Keep disjoint edits disjoint. One enclosing rectangle for a scattered
    # selection would invalidate everything between the edits.
    bounds = []
    for layer in (old, new):
        selected = layer.array[_positions(layer, changed)]
        if len(selected):
            bounds.append(shapely.bounds(selected))
    if not bounds:
        return np.empty(0, dtype=object)
    xy = np.concatenate(bounds)
    xy = xy[np.isfinite(xy).all(axis=1)]
    return shapely.box(xy[:, 0] - tolerance, xy[:, 1] - tolerance,
                       xy[:, 2] + tolerance, xy[:, 3] + tolerance)


def _nearby(tree, ids, boxes):
    return {ids[i] for i in tree.query(boxes)[1]} if len(boxes) else set()
