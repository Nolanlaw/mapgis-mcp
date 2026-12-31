"""Standard sheet boundaries and unambiguous edge matching."""
from collections import defaultdict
from dataclasses import dataclass
import math
from pathlib import Path

import numpy as np
from pyproj import Transformer
from shapely.geometry import LineString, MultiPolygon, Point, Polygon, box
from shapely.strtree import STRtree

from ..audit.metrics import AREA_FIELDS, LENGTH_FIELDS
from ..comparison import _diff_dicts
from ..foundation import BridgeError, json_text, sha
from ..io.crs_sidecar import make_crs_sidecar, sidecar_path
from ..spatial_index import get_layer_strtree
from .layers import _EPS, _load, _owned, _tolerance
from .output import _publish, _write_layer


def _seam(crs, boundary, requested, tolerance):
    axis, ordinate, low, high = boundary
    transform = Transformer.from_crs(crs.geodetic_crs, crs, always_xy=True)

    def project(value):
        xy = (ordinate, value) if axis == 0 else (value, ordinate)
        return transform.transform(*xy, errcheck=True)

    def densify(a, b, first, last, depth=0):
        mid = (a+b)/2
        point = project(mid)
        if depth == 16 or Point(point).distance(LineString([first, last])) <= max(_EPS, tolerance/64):
            return [last]
        return densify(a, mid, first, point, depth+1)+densify(mid, b, point, last, depth+1)

    first, last = project(low), project(high)
    coords = [first, *densify(low, high, first, last)]
    if requested is not None and requested != 'xy'[axis]:
        if (not isinstance(requested, dict) or set(requested) != {'xy'[axis]}
                or type(requested['xy'[axis]]) not in (int, float) or not math.isfinite(requested['xy'[axis]])):
            raise BridgeError('DBS_BOUNDARY: the selector must identify the shared x or y standard edge')
        value = requested['xy'[axis]]
        if any(abs(point[axis]-value) > tolerance+_EPS for point in coords):
            raise BridgeError('DBS_BOUNDARY: the supplied projected ordinate differs from the standard edge')
        coords = [(value, p[1]) if axis == 0 else (p[0], value) for p in coords]
    return LineString(coords)


def _paths(geometry):
    if geometry.geom_type == 'LineString':
        return {(0, 0): list(geometry.coords)}
    parts = geometry.geoms if geometry.geom_type == 'MultiPolygon' else (geometry,)
    return {(part, ring): list(shape.coords) for part, polygon in enumerate(parts)
            for ring, shape in enumerate((polygon.exterior, *polygon.interiors))}


@dataclass
class Contact:
    row: int
    path: tuple
    start: int
    stop: int
    coords: list
    along: tuple
    reverse: bool

    @property
    def geometry(self):
        return Point(self.coords[0]) if len(self.coords) == 1 else LineString(self.coords)

    def record(self, layer):
        return {'record_id': layer.ids[self.row], 'part': self.path[0], 'ring': self.path[1],
                'coordinates': [list(point) for point in self.coords], 'along_boundary_m': list(self.along)}


def _contacts(layer, seam, tolerance):
    found, paths = [], {}
    areal = layer.reader.shapeType == 'POLYGON'
    limit = tolerance+_EPS
    tree = get_layer_strtree(layer.path, layer.digest, layer.reader.geom)
    rows = tree.query(seam, predicate='dwithin', distance=limit)
    for row in np.sort(rows).tolist():
        geometry = layer.reader.geom[row]
        paths[row] = _paths(geometry)
        for key, coords in paths[row].items():
            near = [Point(point).distance(seam) <= limit for point in coords]
            if areal and any(near) and not all(near):
                start = next(i for i, match in enumerate(near[:-1]) if not match)
                coords = coords[start:-1]+coords[:start+1]
                near = near[start:-1]+near[:start+1]
                paths[row][key] = coords
            i = 0
            while i < len(coords):
                if not near[i]:
                    i += 1
                    continue
                j = i+1
                while j < len(coords) and near[j]:
                    j += 1
                if j-i > 1 or (not areal and (i == 0 or j == len(coords))):
                    points = coords[i:j]
                    first, last = (seam.project(Point(points[index])) for index in (0, -1))
                    if first != last or len(points) == 1:
                        reverse = first > last
                        found.append(Contact(row, key, i, j, points[::-1] if reverse else points,
                                             (min(first, last), max(first, last)), reverse))
                i = j
    return found, paths


def _candidates(left, right, tolerance):
    limit = tolerance+_EPS
    # Index contacts projected onto the shared boundary, including endpoint-only WLs.
    tree = STRtree([LineString([(r.along[0], 0), (r.along[1], 0)]) if len(r.coords) > 1
                   else Point(r.along[0], 0) for r in right])
    for a in left:
        lo, hi = a.along
        hits = []
        for index in tree.query(box(lo-limit, -limit, hi+limit, limit)):
            b = right[index]
            if (len(a.coords) == 1) != (len(b.coords) == 1):
                continue
            c, d = b.along
            if (max(abs(lo-c), abs(hi-d)) <= limit or min(hi, d) > max(lo, c)+_EPS):
                hits.append(int(index))
        yield sorted(hits)


def _midpoints(a, b):
    if len(a.coords) == 1:
        return [tuple((x+y)/2 for x, y in zip(a.coords[0], b.coords[0]))]
    lines = (a.geometry, b.geometry)
    fractions = {0., 1.}
    for line in lines:
        fractions.update(line.project(Point(p), normalized=True) for p in line.coords[1:-1])
    return [tuple((x+y)/2 for x, y in zip(*(line.interpolate(t, normalized=True).coords[0] for line in lines)))
            for t in sorted(fractions)]


def _attribute_conflicts(left, right):
    differences = _diff_dicts(left, right)
    # Mirrored midpoint snaps can differ by a few ULPs in a derived measure.
    for name in list(differences):
        if (name.upper() in AREA_FIELDS | LENGTH_FIELDS
                and isinstance(left.get(name), float) and isinstance(right.get(name), float)
                and math.isclose(left[name], right[name], rel_tol=1e-12, abs_tol=1e-12)):
            del differences[name]
    return differences


def _measure(left, right, boundary, selected, tolerance, key_fields, snap):
    seam = _seam(left.layers['wt'].crs, boundary, selected, tolerance)
    findings, matches, edits = [], [], {}
    for kind in ('wl', 'wp'):
        a, b = left.layers[kind], right.layers[kind]
        keys = key_fields.get(kind, ()) if isinstance(key_fields, dict) else key_fields
        if (not isinstance(keys, (list, tuple)) or any(not isinstance(key, str) for key in keys)
                or set(keys)-{field['name'] for field in a.schema}):
            raise BridgeError(f'DBS_SCHEMA: unknown key field for {kind}')
        first, paths_a = _contacts(a, seam, tolerance)
        second, paths_b = _contacts(b, seam, tolerance)
        choices = list(_candidates(first, second, tolerance))
        reverse = defaultdict(list)
        for src, options in enumerate(choices):
            for dst in options:
                reverse[dst].append(src)
        changes_a, changes_b = defaultdict(list), defaultdict(list)
        paired = set()
        for i, options in enumerate(choices):
            p = first[i]
            if len(options) != 1 or len(reverse[options[0]]) != 1:
                findings.append({'code': 'EDGE_UNMATCHED', 'layer': kind, 'sheet_id': left.code,
                                 'edge': p.record(a), 'reason': 'ambiguous' if options else 'no_candidate'})
                continue
            j = options[0]
            paired.add(j)
            q = second[j]
            gap = max(p.geometry.hausdorff_distance(q.geometry), math.dist(p.coords[0], q.coords[0]),
                      math.dist(p.coords[-1], q.coords[-1]))
            difference = _attribute_conflicts(a.attrs(p.row), b.attrs(q.row))
            pair = {'layer': kind, 'left': p.record(a), 'right': q.record(b),
                    'gap_m': gap, 'attribute_conflicts': difference,
                    'key_conflicts': [key for key in keys if key in difference]}
            matches.append(pair)
            if gap > _EPS:
                findings.append({'code': 'EDGE_GAP', **pair})
            if difference:
                findings.append({'code': 'EDGE_ATTR_CONFLICT', **pair})
            if snap and not difference and _EPS < gap <= tolerance+_EPS:
                midpoint = _midpoints(p, q)
                for edge, target in ((p, changes_a), (q, changes_b)):
                    target[edge.row, edge.path].append((edge.start, edge.stop, midpoint[::-1] if edge.reverse else midpoint))
                pair['snapped'] = True
        for j, q in enumerate(second):
            if j not in paired:
                findings.append({'code': 'EDGE_UNMATCHED', 'layer': kind, 'sheet_id': right.code,
                                 'edge': q.record(b), 'reason': 'ambiguous' if reverse[j] else 'no_candidate'})
        for sheet, layer, paths, changes in ((left, a, paths_a, changes_a), (right, b, paths_b, changes_b)):
            if changes:
                edits[sheet.code, kind] = _apply_contacts(layer, paths, changes)
    return {'sheets': [left.code, right.code], 'boundary_axis': 'xy'[boundary[0]],
            'boundary_bounds': list(seam.bounds), 'tolerance_m': tolerance,
            'matches': matches, 'findings': findings}, edits


def _apply_contacts(layer, paths, changes):
    updated = {}
    for (row, key), replacements in changes.items():
        path = paths[row][key]
        for start, stop, midpoint in sorted(replacements, reverse=True):
            path[start:stop] = midpoint
    for row in {row for row, _ in changes}:
        path = paths[row]
        if layer.reader.shapeType == 'LINE':
            geometry = LineString(path[0, 0])
            valid = geometry.is_simple
        else:
            polygons = [Polygon(path[part, 0], [ring for (part_id, ring_id), ring in path.items()
                        if part_id == part and ring_id > 0]) for part in sorted({key[0] for key in path})]
            geometry = polygons[0] if len(polygons) == 1 else MultiPolygon(polygons)
            valid = geometry.area > 0
        if not valid or geometry.is_empty or not geometry.is_valid:
            raise BridgeError('DBS_TOPOLOGY: the proposed midpoint geometry is invalid')
        updated[row] = geometry
    return updated


def edge_match_sheets(left_sheet, right_sheet, *, boundary_x_or_y=None, tolerance,
                      policy='strict_report', key_fields=(), root=None, output_dir=None):
    """Match WL contacts and WP edge runs. Write only unambiguous equal-attribute midpoint repairs."""
    tolerance = _tolerance(tolerance)
    if policy not in ('strict_report', 'midpoint_snap_matching_attrs'):
        raise BridgeError('DBS_POLICY')
    if isinstance(key_fields, dict) and set(key_fields)-{'wl', 'wp'}:
        raise BridgeError('DBS_SCHEMA: key_fields only applies to wl and wp')
    loaded, pairs = _load([left_sheet, right_sheet])
    report, edits = _measure(*pairs[0], boundary_x_or_y, tolerance, key_fields,
                             policy == 'midpoint_snap_matching_attrs')
    report.update(policy=policy, source_sheets=[sheet.binding() for sheet in loaded])
    if not edits:
        return {**report, 'branches': []}
    if root is None:
        raise BridgeError('DBS_WRITE_ROOT_REQUIRED: supply the owning workspace for native branches')
    root = Path(root).resolve()
    signature = sha(json_text(report).encode('utf-8'))[:20]
    output = _owned(root, output_dir or f'deliverables/dbs/seam-{signature}')

    def render(stages):
        branches = []
        for sheet in loaded:
            folder = stages/sheet.code
            folder.mkdir()
            layers = {}
            for kind, layer in sheet.layers.items():
                target = folder/(sheet.code+'.'+kind)
                changed = edits.get((sheet.code, kind))
                if changed:
                    selected = [(sheet.code, layer, row, changed.get(row, geom))
                                for row, geom in enumerate(layer.reader.geom)]
                    _write_layer(target, kind, selected, sheet.scale)
                else:
                    target.write_bytes(layer.blob)
                    if layer.sidecar:
                        sidecar_path(target).write_text(
                            json_text(make_crs_sidecar(target.name, layer.blob, layer.crs)), encoding='utf-8')
                layers[kind] = {'file': str(output/target.relative_to(stages)), 'expected_sha256': sha(target.read_bytes())}
            branches.append({'sheet_id': sheet.code, 'layers': layers})
        return {**report, 'branches': branches}

    return _publish(output, loaded, report, render)
