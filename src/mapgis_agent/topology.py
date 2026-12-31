"""Check native WP region walks against the pinned reader's arc ownership.

The existing mapgis2shp reader supplies geometry and topology decoding. This
checks the separate native drawing walk, which a geometry-only read can miss.
"""
from __future__ import annotations

from dataclasses import dataclass
import io
import math
from pathlib import Path
import struct

from pymapgis.reader import _attribute_record_origin, _read_topology_table, _read_lines, _read_line_params, _read_crs
import numpy as np
import shapely

from .attribute_codec import decode as decode_attribute, read_header
from .foundation import BridgeError, sha, scalar
from .io.native import native_ids
from .snapshot import read_native


def _attribute_table(blob, sections, index):
    """Only signed attribute tables have records. WP also uses metadata-only sections."""
    start, size = sections[index]
    if size < 348 or blob[start:start+2] != b'\x60\x44' or blob[start+320:start+322] != b'\x60\x44':
        return None
    count, width, fields = read_header(io.BytesIO(blob), start)
    origin = start + _attribute_record_origin(blob[start:start+348], size)[0]
    if origin + count * width > start + size:
        raise BridgeError('SCHEMA_ATTRIBUTE_TABLE_LAYOUT')
    descriptors = {f.name: blob[start+348+i*39:start+387+i*39] for i, f in enumerate(fields)}
    if len(descriptors) != len(fields):
        raise BridgeError('SCHEMA_ATTRIBUTE_FIELD_LAYOUT')
    return dict(count=count, width=width, fields=fields, data=origin, descriptors=descriptors)


def _wp_arc_records(file: str | Path, *,
                    native_data: tuple[bytes, object, list[tuple[int, int]]] | None = None):
    blob, reader, sections = native_data if native_data is not None else read_native(Path(file))
    if reader.shapeType != 'POLYGON':
        raise BridgeError('TOPOLOGY: WP required')
    _, factor = _read_crs(io.BytesIO(blob))
    geometry = _read_lines(io.BytesIO(blob), *sections[0], *sections[1], factor)
    topology = _read_topology_table(io.BytesIO(blob), *sections[3])
    parameters = _read_line_params(io.BytesIO(blob), *sections[0])
    # Keep the original numeric row coercion and physical slots, including deleted arcs.
    columns = parameters.columns.tolist()
    values = parameters.to_numpy()
    records = {}
    if len(geometry) != len(topology):
        raise BridgeError('TOPOLOGY: arc/owner count differs')
    for aid, (line, row) in enumerate(zip(geometry, topology), 1):
        if not blob[sections[0][0] + aid * 57]:
            continue
        records[aid] = {'arc_id': aid, 'owner_region_ids': sorted({int(v) for v in row[2:4] if v}),
            'node_ids': [int(v) for v in row[:2]], 'coordinates': [list(p) for p in line.coords],
            'style': {k: scalar(v) for k, v in zip(columns, values[aid - 1].tolist())}}
    return blob, reader, sections, records


def _wp_nodes(records:dict)->dict:
    """WP node identities come from the arc topology, not the network table."""
    nodes={}
    for aid,arc in records.items():
        if arc['node_ids']==[0,0] and arc['coordinates'][0]==arc['coordinates'][-1]:continue
        for identity,index in zip(arc['node_ids'],(0,-1)):
            if identity<1:raise BridgeError('NODE_TOPOLOGY: active arc has no endpoint node identity')
            point=arc['coordinates'][index]
            node=nodes.setdefault(identity,{'node_id':identity,'coordinates':list(point),
                                          'incident_arc_ids':set(),'owner_region_ids':set()})
            if any(not math.isclose(a,b,rel_tol=0,abs_tol=1e-7) for a,b in zip(point,node['coordinates'])):
                raise BridgeError('NODE_TOPOLOGY: incident arc endpoints disagree')
            node['incident_arc_ids'].add(aid);node['owner_region_ids'].update(arc['owner_region_ids'])
    for node in nodes.values():
        for key in ('incident_arc_ids','owner_region_ids'):node[key]=sorted(node[key])
    return nodes


def read_wp_arcs(file: str, expected_sha256: str, offset: int = 0, limit: int = 20,
                 arc_ids: list[int] | None = None) -> dict:
    """Read saved WP arc identity, ownership and geometry in source map units."""
    if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 100:
        raise BridgeError('TOPOLOGY_PAGE: offset >= 0, limit 1..100')
    blob, reader, sections, records = _wp_arc_records(file)
    if sha(blob) != expected_sha256:
        raise BridgeError('STALE_SOURCE')
    topology = validate_wp_topology(file, native_data=(blob, reader, sections))
    ids = sorted(records)
    if arc_ids is not None:
        if (not isinstance(arc_ids, list) or not arc_ids or len(arc_ids) != len(set(arc_ids))
                or any(type(v) is not int or v not in records for v in arc_ids)):
            raise BridgeError('TOPOLOGY_ARC_IDS: unique active arc IDs required')
        ids = sorted(arc_ids)
    if Path(file).read_bytes() != blob:
        raise BridgeError('STALE_DURING_TOPOLOGY_READ')
    selected = ids[offset:offset + limit]
    selected_nodes={nid for aid in selected for nid in records[aid]['node_ids']}
    try:
        nodes=_wp_nodes(records);node_status='VALIDATED_ENDPOINT_IDENTITIES'
    except BridgeError as exc:
        nodes={};node_status=str(exc)
    attribute_tables={}
    for kind,index,rows in [('arc',2,records),('node',5,nodes)]:
        table=_attribute_table(blob,sections,index)
        attribute_tables[kind]={'fields':[f.name for f in table['fields']] if table else [],
                               'stored_rows':table['count']-1 if table else 0,'identity':'physical '+kind+' ID'}
        for identity,row in rows.items():
            data=table['data']+identity*table['width'] if table else 0
            exists=table and identity<table['count'] and blob[data]==1
            row['attributes']={f.name:scalar(decode_attribute(blob[data:data+table['width']],f)) for f in table['fields']} if exists else None
    return {'file': str(Path(file).resolve()), 'source_sha256': expected_sha256, 'topology': topology,
        'arcs': [records[aid] for aid in selected], 'total': len(ids),
        'nodes':[nodes[nid] for nid in sorted(selected_nodes) if nid in nodes],'node_topology':node_status,
        'attribute_tables':attribute_tables,'unassigned_closed_arc_ids':[aid for aid in selected if records[aid]['node_ids']==[0,0]],
        'node_scope':'nodes touching the returned arcs; incident_arc_ids and owner_region_ids cover the whole file',
        'next_offset': offset + len(selected) if offset + len(selected) < len(ids) else None,
        'coordinate_frame': 'source map units; raw drawing scale already applied',
        'identity': 'arc_id is independent of region physical IDs and attribute ID values'}


@dataclass(frozen=True, slots=True)
class WPDependencyGraph:
    """Validated native dependencies. Arc coordinates are raw drawing units."""
    region_to_arcs: dict[int, frozenset[int]]
    arc_to_regions: dict[int, frozenset[int]]
    arc_to_nodes: dict[int, tuple[int, int]]
    node_to_arcs: dict[int, frozenset[int]]
    region_walk_summary: dict[int, int]
    active_regions: frozenset[int]
    arc_points: dict[int, tuple]
    digest: str
    sections: tuple
    shared_arcs: int
    orphan_arcs: int
    rings: int
    dirty_arcs: frozenset[int] | None = None

    def report(self):
        return {'status': 'PASS', 'regions': len(self.active_regions), 'active_arcs': len(self.arc_points),
                'shared_arcs': self.shared_arcs, 'orphan_arcs': self.orphan_arcs, 'rings': self.rings,
                'checks': ['active owners', 'native signed walks', 'closed rings', 'geometry validity']}


def _table(blob, section, width):
    start, size = section
    return np.frombuffer(blob, np.uint8, size, start).reshape(-1, width)[1:]


def _active_regions(blob, reader, sections):
    if reader.shapeType != 'POLYGON':
        raise BridgeError('TOPOLOGY: WP required')
    arc_bytes, param_bytes = sections[0][1], sections[8][1]
    if arc_bytes % 57 or param_bytes % 40 or sections[3][1] != arc_bytes // 57 * 24:
        raise BridgeError('TOPOLOGY: inconsistent native record tables')
    ids = (np.flatnonzero(_table(blob, sections[8], 40)[:, 0] == 1) + 1).tolist()
    if ids != native_ids(reader):
        raise BridgeError('TOPOLOGY: active region flags and arc ownership differ')
    return frozenset(ids)


def _read_arc(blob, sections, aid, active):
    pos = sections[0][0] + aid * 57
    flag = blob[pos]
    start, end, left, right = struct.unpack_from('<4i', blob, sections[3][0] + aid * 24)
    owners = frozenset(pid for pid in (left, right) if pid)
    if not owners <= active or flag not in (0, 1) or owners and not flag:
        raise BridgeError(f'TOPOLOGY: dangling or inactive arc {aid}')
    if not flag:
        return None
    coord_start, coord_bytes = sections[1]
    count, offset = struct.unpack_from('<2i', blob, pos + 10)
    if count < 2 or offset < 0 or offset + count * 16 > coord_bytes:
        raise BridgeError(f'TOPOLOGY: coordinate pool for arc {aid}')
    pos = coord_start + offset
    points = tuple(struct.iter_unpack('<2d', memoryview(blob)[pos:pos + count * 16]))
    if not all(math.isfinite(n) for p in points for n in p):
        raise BridgeError('TOPOLOGY: nonfinite coordinate')
    return owners, (start, end), points


def _same(a, b):
    return all(math.isclose(x, y, rel_tol=0, abs_tol=1e-7) for x, y in zip(a, b))


def _walk_rings(blob, sections, rid, owned, arcs):
    coord_start, coord_bytes = sections[1]
    count, offset = struct.unpack_from('<2i', blob, sections[8][0] + rid * 40 + 1)
    if count < 2 or offset < 0 or offset + count * 4 > coord_bytes:
        raise BridgeError(f'TOPOLOGY: native walk for region {rid}')
    walk = struct.unpack_from(f'<{count}i', blob, coord_start + offset)
    used, first, last, vertices, rings = set(), None, None, 0, 0
    # Native drawing walks use clockwise rings for BOTH shells and holes.
    # Translate to the first vertex before summation to avoid cancellation
    # at zone-prefixed eastings. A reversed closed arc still passes closure.
    twice_area = 0.
    for signed in (*walk[1:], 0):
        if not signed:
            if first is None or not _same(first, last):
                raise BridgeError(f'TOPOLOGY: open or empty ring in region {rid}')
            if not math.isfinite(twice_area) or twice_area >= 0:
                raise BridgeError(f'TOPOLOGY: reversed or zero-area directed ring {rings + 1} in region {rid}')
            twice_area = 0.
            rings += 1
            first = last = None
            continue
        aid = abs(signed)
        if aid not in arcs or aid not in owned:
            raise BridgeError(f'TOPOLOGY: invalid arc {aid} in region {rid}')
        points = arcs[aid]
        start, end = (points[0], points[-1]) if signed > 0 else (points[-1], points[0])
        if last is not None and not _same(last, start):
            raise BridgeError(f'TOPOLOGY: disconnected walk in region {rid}')
        if first is None:
            first = start
        x0, y0 = first
        path = points if signed > 0 else reversed(points)
        x, y = (last or first)
        x, y = x - x0, y - y0
        for px, py in path:
            u, v = px - x0, py - y0
            twice_area += x * v - y * u
            x, y = u, v
        last = end
        vertices += len(points)
        used.add(aid)
    if used != owned or walk[0] != vertices + rings:
        raise BridgeError(f'TOPOLOGY: walk and ownership differ in region {rid}')
    return rings


def _check_geometry(geoms):
    if shapely.is_empty(geoms).any() or not shapely.is_valid(geoms).all():
        raise BridgeError('TOPOLOGY: invalid polygon geometry')


def build_wp_dependency_graph(blob, reader, sections) -> WPDependencyGraph:
    """Use exactly the same walk and storage checks for full and partial audits."""
    try:
        active = _active_regions(blob, reader, sections)
        arcs, regions, nodes, incident = {}, {}, {}, {}
        owned = {rid: set() for rid in active}
        shared = orphan = 0
        for aid in range(1, sections[0][1] // 57):
            record = _read_arc(blob, sections, aid, active)
            if record is None:
                continue
            owners, endpoints, points = record
            arcs[aid], regions[aid], nodes[aid] = points, owners, endpoints
            for rid in owners:
                owned[rid].add(aid)
            for node in endpoints:
                if node:
                    incident.setdefault(node, set()).add(aid)
            shared += len(owners) == 2
            orphan += not owners
        walks = {rid: _walk_rings(blob, sections, rid, owned[rid], arcs) for rid in sorted(active)}
        _check_geometry(reader.geom)
        return WPDependencyGraph(
            {r: frozenset(a) for r, a in owned.items()}, regions, nodes,
            {n: frozenset(a) for n, a in incident.items()}, walks, active, arcs, sha(blob),
            tuple(sections), shared, orphan, sum(walks.values()))
    except BridgeError:
        raise
    except (ValueError, IndexError, KeyError, struct.error) as exc:
        raise BridgeError('TOPOLOGY: invalid WP structure') from exc


def validate_wp_topology(file: str | Path, *,
                         native_data: tuple[bytes, object, list[tuple[int, int]]] | None = None) -> dict:
    try:
        data = native_data if native_data is not None else read_native(Path(file))
        return build_wp_dependency_graph(*data).report()
    except BridgeError:
        raise
    except (ValueError, IndexError, KeyError, struct.error) as exc:
        raise BridgeError('TOPOLOGY: invalid WP structure') from exc


def _pool_edits(table, field, stride, changes):
    """Find every row whose referenced byte interval changed, including aliases."""
    if not len(changes):
        return set()
    refs = table[:, field:field + 8].view('<i4').astype(np.int64)
    starts = refs[:, 1]
    ends = starts + refs[:, 0] * stride
    touched = np.searchsorted(changes, starts) < np.searchsorted(changes, ends)
    return set((np.flatnonzero(touched & (table[:, 0] == 1)) + 1).tolist())


def _digest(blob, reader):
    snapshot = getattr(reader, '_snapshot', None)
    return snapshot.blob_sha256 if snapshot is not None and snapshot.blob is blob else sha(blob)


def _wp_changes(before, after, graph, changed_region_ids, changed_arc_ids):
    old, old_reader, s0 = before
    new, reader, s1 = after
    if (graph.digest != _digest(old, old_reader) or graph.sections != tuple(s0)
            or any(s0[i][1] != s1[i][1] for i in (0, 1, 3, 8))
            or _active_regions(new, reader, s1) != graph.active_regions):
        return None
    regions, arcs = set(changed_region_ids or ()), set(changed_arc_ids or ())
    if not regions <= graph.active_regions or not arcs <= graph.arc_points.keys():
        return None
    a, b = s0[1][0], s1[1][0]
    size = s0[1][1]
    changes = np.flatnonzero(np.frombuffer(old, np.uint8, size, a) != np.frombuffer(new, np.uint8, size, b))
    for section, width, target in ((0, 57, arcs), (3, 24, arcs), (8, 40, regions)):
        left, right = _table(old, s0[section], width), _table(new, s1[section], width)
        if section == 0 and not np.array_equal(left[:, 0], right[:, 0]):
            return None
        target.update((np.flatnonzero(np.any(left != right, axis=1)) + 1).tolist())
        if section == 0:
            target.update(_pool_edits(right, 10, 16, changes))
        elif section == 8:
            target.update(_pool_edits(right, 1, 4, changes))
    # A caller can supply mutable Reader triples, including an independently
    # edited geometry. Verified snapshots already bind geometries to native bytes.
    if not hasattr(reader, '_snapshot') or not hasattr(old_reader, '_snapshot'):
        left, right = shapely.to_wkb(old_reader.geom), shapely.to_wkb(reader.geom)
        regions.update(rid for rid, x, y in zip(native_ids(reader), left, right, strict=True) if x != y)
    if old[91:151] != new[91:151] or not regions <= graph.active_regions or not arcs <= graph.arc_points.keys():
        return None
    return regions, arcs


def _check_nodes(graph, arc_ids, factor):
    """Check endpoint identities in map units against *all* incident arcs."""
    nodes = set()
    for aid in sorted(arc_ids):
        start, end = graph.arc_to_nodes[aid]
        points = graph.arc_points[aid]
        if start == end == 0 and points[0] == points[-1]:
            continue
        if min(start, end) < 1:
            raise BridgeError('NODE_TOPOLOGY: active arc has no endpoint node identity')
        nodes.update((start, end))
    for node in nodes:
        first = None
        for aid in sorted(graph.node_to_arcs[node]):
            for endpoint, index in zip(graph.arc_to_nodes[aid], (0, -1)):
                if endpoint != node:
                    continue
                point = tuple(value * factor for value in graph.arc_points[aid][index])
                if first is None:
                    first = point
                if not _same(point, first):
                    raise BridgeError('NODE_TOPOLOGY: incident arc endpoints disagree')


def _advance_graph(before, after, graph, changed_region_ids, changed_arc_ids):
    changes = _wp_changes(before, after, graph, changed_region_ids, changed_arc_ids)
    if changes is None:
        return None
    regions, arcs = changes
    if 4 * len(regions) > len(graph.active_regions) or 4 * len(arcs) > len(graph.arc_points):
        return None
    blob, reader, sections = after
    owned, owners = graph.region_to_arcs.copy(), graph.arc_to_regions.copy()
    nodes, incident = graph.arc_to_nodes.copy(), graph.node_to_arcs.copy()
    points, walks = graph.arc_points.copy(), graph.region_walk_summary.copy()
    shared, orphan, rings = graph.shared_arcs, graph.orphan_arcs, graph.rings
    endpoints = set()
    for aid in arcs:
        old, prev = owners[aid], nodes[aid]
        owners[aid], nodes[aid], points[aid] = _read_arc(blob, sections, aid, graph.active_regions)
        new = owners[aid]
        shared += (len(new) == 2) - (len(old) == 2)
        orphan += (not new) - (not old)
        regions.update(old | new)
        for rid in old - new:
            owned[rid] = owned[rid] - {aid}
        for rid in new - old:
            owned[rid] = owned[rid] | {aid}
        for node in set(prev) - {0}:
            incident[node] = incident[node] - {aid}
            if not incident[node]:
                del incident[node]
        for node in set(nodes[aid]) - {0}:
            incident[node] = incident.get(node, frozenset()) | {aid}
        endpoints.update(prev)
        endpoints.update(nodes[aid])

    # Expand across the old and new boundaries, including neighbours that
    # ceased to share an arc or endpoint in the new version.
    dirty_arcs = set(arcs)
    for rid in regions:
        dirty_arcs.update(owned[rid] | graph.region_to_arcs[rid])
    for aid in dirty_arcs:
        endpoints.update(nodes[aid])
    for node in endpoints:
        dirty_arcs.update(incident.get(node, ()))
        dirty_arcs.update(graph.node_to_arcs.get(node, ()))
    for aid in dirty_arcs:
        regions.update(owners[aid] | graph.arc_to_regions[aid])
    if 4 * len(regions) > len(owned) or 4 * len(dirty_arcs) > len(points):
        return None
    for rid in sorted(regions):
        count = _walk_rings(blob, sections, rid, owned[rid], points)
        rings += count - walks[rid]
        walks[rid] = count
    if regions:
        snapshot = getattr(reader, '_snapshot', None)
        index = snapshot.id_to_row if snapshot else {v: i for i, v in enumerate(native_ids(reader))}
        _check_geometry([reader.geom[index[rid]] for rid in regions])
    updated = WPDependencyGraph(owned, owners, nodes, incident, walks, graph.active_regions,
                                points, _digest(blob, reader), tuple(sections), shared, orphan, rings, frozenset(arcs))
    if dirty_arcs:
        _check_nodes(updated, dirty_arcs, _read_crs(io.BytesIO(blob))[1])
    return updated


def validate_wp_topology_incremental(before_data, after_data, *, changed_region_ids=None,
                                     changed_arc_ids=None, before_graph=None, _graph_out=None):
    """Hints can enlarge the edit set, never hide coordinate or walk changes."""
    try:
        graph = before_graph or build_wp_dependency_graph(*before_data)
    except (BridgeError, ValueError, TypeError, IndexError, KeyError, struct.error, OverflowError, shapely.GEOSException):
        graph = None
    if graph is None:
        return validate_wp_topology('', native_data=after_data)
    try:
        updated = _advance_graph(before_data, after_data, graph, changed_region_ids, changed_arc_ids)
    except BridgeError:
        raise
    except (ValueError, TypeError, IndexError, KeyError, struct.error, OverflowError, shapely.GEOSException):
        updated = None
    if updated is None:
        return validate_wp_topology('', native_data=after_data)
    if _graph_out is not None:
        _graph_out.append(updated)
    return updated.report()
