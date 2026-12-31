"""Label anchor ownership, cardinality and WT annotation footprints."""
from dataclasses import dataclass
import io
import math

import numpy as np
from pymapgis.reader import _read_crs
from shapely import STRtree, box

from .cache import _cached, _remember, _DRC_LABEL_CACHE
from .changes import _edit_boxes, _nearby, _positions
from .layers import _coords, _topology
from .merge import _public_findings


@dataclass(frozen=True)
class _Labels:
    owners: dict
    labels: dict
    point_events: dict
    polygon_events: dict


def _label_map(points, polygons, point_audit, polygon_audit, previous=None,
               dirty_points=None, dirty_polygons=None):
    """Update both directions, including labels that left their old polygon."""
    owners = previous.owners.copy() if previous else {}
    labels = previous.labels.copy() if previous else {}
    point_events = previous.point_events.copy() if previous else {}
    polygon_events = previous.polygon_events.copy() if previous else {}
    if previous is None:
        dirty_points, dirty_polygons = set(points.ids), set(polygons.ids)
        rows = np.arange(len(points.ids))
    else:
        rows = _positions(points, dirty_points)
        for pid in dirty_points:
            point_events.pop(pid, None)
            dirty_polygons.update(owners.pop(pid, ()))
    rows = rows[~point_audit.empty[rows]]
    valid = polygon_audit.valid & ~polygon_audit.empty
    tree = polygon_audit.tree if valid.all() else STRtree(np.where(valid, polygons.array, None))
    src, dst = tree.query(points.array[rows], predicate='within')
    added = {}
    for i, j in zip(rows[src], dst):
        pid, rid = points.ids[i], polygons.ids[j]
        owners.setdefault(pid, []).append(rid)
        added.setdefault(rid, []).append(pid)
        dirty_polygons.add(rid)
    for i in _positions(points, dirty_points):
        pid = points.ids[i]
        count = len(owners.get(pid, ()))
        if count != 1:
            point_events[pid] = _topology('DRC_LABEL_AMBIGUOUS' if count else 'DRC_LABEL_OUTSIDE', 'ERROR',
                'Label point must be in exactly one polygon interior.',
                'Place the label point inside its intended polygon.', points, [pid], _coords(points.geometries[i]))
    for rid in dirty_polygons:
        polygon_events.pop(rid, None)
        retained = [pid for pid in labels.pop(rid, ()) if pid not in dirty_points]
        i = polygons.snapshot.id_to_row.get(rid)
        if i is None or not valid[i]:
            continue
        identities = labels[rid] = sorted(retained + added.get(rid, []))
        if len(identities) != 1:
            polygon_events[rid] = _topology('DRC_MULTIPLE_LABELS' if identities else 'DRC_UNLABELLED_POLYGON',
                'ERROR', f'Polygon contains {len(identities)} label points.',
                'Keep exactly one label point per polygon.', polygons, [rid], _coords(polygons.geometries[i]),
                label_record_ids=identities, label_file=str(points.path))
    result = _Labels(owners, labels, point_events, polygon_events)
    size = (512 * (len(owners) + len(labels)) + 1024 * (len(point_events) + len(polygon_events))
            + 64 * sum(map(len, owners.values())))
    return _remember(_DRC_LABEL_CACHE, (points.digest, polygons.digest), result, size)


def _label_findings(points, polygons, audits, history):
    current_p, current_r = audits[id(points)], audits[id(polygons)]
    if id(polygons) in history:
        old_poly, base_r, poly_changes = history[id(polygons)]
        old_point, base_p, point_changes = history.get(id(points), (points, current_p, None))
        key = old_point.digest, old_poly.digest
        previous = _cached(_DRC_LABEL_CACHE, key)
        if previous is None:
            previous = _label_map(old_point, old_poly, base_p, base_r)
        dirty_polygons = poly_changes.all_ids
        boxes = _edit_boxes(old_poly, polygons, dirty_polygons, 0)
        dirty_points = point_changes.all_ids if point_changes else set()
        dirty_points.update(_nearby(base_p.tree, old_point.ids, boxes))
        dirty_points.update(_nearby(current_p.tree, points.ids, boxes))
        labels = _label_map(points, polygons, current_p, current_r, previous, dirty_points, dirty_polygons)
    else:
        labels = _label_map(points, polygons, current_p, current_r)
    yield from _public_findings((labels.point_events[k] for k in sorted(labels.point_events)), points)
    yield from _footprint_findings(points, polygons, labels.owners)
    yield from _public_findings((labels.polygon_events[k] for k in sorted(labels.polygon_events)),
                                polygons, points.path)



def _footprint_findings(points, polygons, owners):
    """Use the placement engine's unpadded rotated AABB, in source units.

    Read current text and styles even if only the WT glyphs changed while
    the cached anchor-to-polygon relationships stayed identical.
    """
    from ..label_placement import Label, text_box

    factor = _read_crs(io.BytesIO(points.blob))[1]
    for row, pid in enumerate(points.ids):
        assigned = owners.get(pid, ())
        if len(assigned) != 1:
            continue
        text = points.snapshot.annotation_text(pid)
        if not text:
            continue
        style = points.snapshot.row_style(row)
        height, width = style.get('height'), style.get('width')
        if not height or not width or min(height, width) <= 0:
            continue
        anchor = points.geometries[row]
        label = Label(pid, text, anchor.x, anchor.y, height * factor, width * factor,
                      style.get('angle') or 0., (style.get('spacing') or 0.) * factor)
        bounds = text_box(label, padding=0.)
        if not all(map(math.isfinite, bounds)):
            continue
        footprint = box(*bounds)
        region = polygons.geometries[polygons.snapshot.id_to_row[assigned[0]]]
        if footprint.area <= 0 or region.covers(footprint):
            continue
        outside = 1 - footprint.intersection(region).area / footprint.area
        if outside > .5:
            yield _topology('DRC_LABEL_BOX_OUTSIDE', 'ERROR',
                            'More than half the annotation box lies outside the anchor polygon.',
                            'Move the annotation or reduce its dimensions.', points, [pid], _coords(anchor),
                            polygon_record_id=assigned[0], bounds=list(bounds), outside_fraction=outside)
