"""Immutable saved layers, geometry validity and common diagnostic formatting."""
from __future__ import annotations

from dataclasses import dataclass, field
from functools import cached_property
import math
from pathlib import Path
import re

import numpy as np
import shapely
from shapely import STRtree
from shapely.validation import explain_validity

from ..foundation import BridgeError
from ..snapshot import ImmutableNativeSnapshot, read_snapshot


@dataclass(frozen=True)
class Layer:
    path: Path
    digest: str
    reader: object
    ids: tuple[int, ...]
    scale: float | None
    role: str | None
    blob: bytes | None = field(default=None, repr=False)
    sections: tuple[tuple[int, int], ...] | None = None
    snapshot: ImmutableNativeSnapshot | None = field(default=None, repr=False)

    @property
    def array(self):
        return self.snapshot.geom_array if self.snapshot else np.asarray(self.geometries, dtype=object)

    @property
    def native_data(self):
        return self.blob, self.reader, self.sections

    @property
    def kind(self):
        return self.reader.shapeType

    @property
    def crs(self):
        return getattr(self.reader, 'effective_crs', self.reader.crs) or None

    @property
    def geometries(self):
        return self.reader.geom

    @cached_property
    def geometry_masks(self):
        geoms = self.array
        return shapely.is_empty(geoms), shapely.is_valid(geoms)

    @cached_property
    def polygon_index(self):
        # The area and label checks use the same valid subset of the saved layer.
        empty, valid = self.geometry_masks
        keep = valid & ~empty
        return STRtree(np.asarray(self.geometries, dtype=object)[keep]), np.asarray(self.ids, dtype=object)[keep]


def read_layer(source):
    if isinstance(source, (str, Path)):
        source = {'file': str(source)}
    elif hasattr(source, 'model_dump'):
        source = source.model_dump()
    if not isinstance(source, dict) or not isinstance(source.get('file'), str):
        raise BridgeError('INVALID_TOOL_ARGUMENTS: an audit layer requires a file')
    snapshot = read_snapshot(source['file'], expected_sha256=source.get('expected_sha256'))
    return Layer(snapshot.path, snapshot.blob_sha256, snapshot.readonly_reader_facade(),
                 snapshot.ids, snapshot.scale, source.get('role'), snapshot.blob, snapshot.sections, snapshot)


def _coords(geometry):
    if geometry is None or geometry.is_empty:
        return None
    point = geometry.representative_point()
    return [float(point.x), float(point.y)] if math.isfinite(point.x) and math.isfinite(point.y) else None


def _finding(rule, category, severity, message, fix, layer=None, ids=(), coords=None, **details):
    return {'rule_id': rule, 'category': category, 'severity': severity, 'message': message,
            'file': str(layer.path) if isinstance(layer, Layer) else (str(layer) if layer else None),
            'record_ids': list(ids), 'coords': coords, 'suggested_fix': fix, **details}


def _topology(rule, severity, message, fix, layer, ids, coords, **details):
    return _finding(rule, 'topology', severity, message, fix, layer, ids, coords, **details)


def _intersecting_pairs(tree, geometries, rows=None):
    if rows is None:
        left, right = tree.query(geometries, predicate='intersects')
        unique = left < right
        return left[unique], right[unique]
    # A dirty feature can be the second member of a pair. Include clean
    # neighbours on either side, visiting dirty/dirty pairs only once.
    local, other = tree.query(geometries[rows], predicate='intersects')
    src = rows[local]
    dirty = np.zeros(len(geometries), dtype=bool)
    dirty[rows] = True
    keep = (src < other) | ~dirty[other]
    return np.minimum(src, other)[keep], np.maximum(src, other)[keep]


def _geometry_issues(layer, rows, empty, valid):
    invalid = empty | ~valid
    selected = np.arange(len(layer.ids)) if rows is None else rows
    mask = invalid[selected]
    if layer.kind == 'LINE':
        mask |= ~shapely.is_simple(layer.array[selected])
    for i in selected[mask]:
        geom, rid = layer.geometries[i], layer.ids[i]
        if invalid[i]:
            explanation = explain_validity(geom)
            match = re.search(r'\[([-\d.eE+]+) ([-\d.eE+]+)\]', explanation)
            xy = [float(v) for v in match.groups()] if match else _coords(geom)
            rule = 'DRC_SELF_INTERSECTION' if 'self-intersection' in explanation.lower() else 'DRC_INVALID_GEOMETRY'
            yield _topology(rule, 'ERROR', 'Active geometry is empty.' if empty[i] else explanation,
                            'Repair geometry and recheck topology.', layer, [rid], xy)
        else:
            yield _topology('DRC_SELF_INTERSECTION', 'ERROR', 'Line intersects itself.',
                            'Split or repair the line at the crossing.', layer, [rid], _coords(geom))
