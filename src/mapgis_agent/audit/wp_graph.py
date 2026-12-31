"""Full and incremental signed WP dependency graph checks."""
from dataclasses import dataclass
from functools import cached_property
import math

import numpy as np
import shapely
from shapely import STRtree
from shapely.geometry import LineString

from ..foundation import BridgeError, sha
from ..topology import WPDependencyGraph, build_wp_dependency_graph, validate_wp_topology_incremental
from .layers import _topology


@dataclass(frozen=True)
class _WPState:
    graph: WPDependencyGraph
    lines: np.ndarray
    positions: dict
    factor: float
    vertices: int
    components: int
    faces: int

    @cached_property
    def tree(self):
        # The old envelopes are needed only when local arc geometry changes.
        return STRtree(self.lines)


def _components(endpoints):
    parents = {}

    def root(vertex):
        parents.setdefault(vertex, vertex)
        while parents[vertex] != vertex:
            parents[vertex] = parents[parents[vertex]]
            vertex = parents[vertex]
        return vertex

    for aid, (start, end) in endpoints.items():
        if start == end == 0:
            start = end = -aid
        parents[root(start)] = root(end)
    return len(parents), len({root(node) for node in parents})


def _check_wp_nodes(graph, factor):
    nodes = {}
    for aid, (start_id, end_id) in graph.arc_to_nodes.items():
        pts = graph.arc_points[aid]
        p0 = (pts[0][0] * factor, pts[0][1] * factor) if factor != 1.0 else pts[0]
        p1 = (pts[-1][0] * factor, pts[-1][1] * factor) if factor != 1.0 else pts[-1]
        if start_id == 0 and end_id == 0 and p0 == p1:
            continue
        for identity, point in ((start_id, p0), (end_id, p1)):
            if identity < 1:
                raise BridgeError('NODE_TOPOLOGY: active arc has no endpoint node identity')
            expected = nodes.setdefault(identity, point)
            if not (math.isclose(point[0], expected[0], rel_tol=0, abs_tol=1e-7)
                    and math.isclose(point[1], expected[1], rel_tol=0, abs_tol=1e-7)):
                raise BridgeError('NODE_TOPOLOGY: incident arc endpoints disagree')


def _full_wp(layer):
    import io
    from pymapgis.reader import _read_crs
    blob = layer.blob
    if blob is None or sha(blob) != layer.digest:
        raise BridgeError('STALE_DURING_TOPOLOGY_READ')
    graph = build_wp_dependency_graph(*layer.native_data)
    factor = _read_crs(io.BytesIO(blob))[1]
    _check_wp_nodes(graph, factor)
    vertices, components = _components(graph.arc_to_nodes)
    arc_ids = list(graph.arc_points)
    lines = np.asarray(
        [LineString(pts if factor == 1.0 else [(x * factor, y * factor) for x, y in pts])
         for pts in graph.arc_points.values()],
        dtype=object,
    )
    faces = 1 + int(shapely.get_num_geometries(shapely.polygonize(lines)))
    return _WPState(graph, lines, {aid: i for i, aid in enumerate(arc_ids)}, factor,
                    vertices, components, faces)


def _face_count(previous, lines, changed):
    """Polygonize disconnected edit components independently in the old and new graph.

    Grow the envelope-intersection component to closure. A clean arc has an
    identical envelope in both versions. Seeding both envelopes of every edit
    makes the old tree sufficient for this search, even after a move.
    """
    scope = set(changed)
    frontier = np.concatenate((previous.lines[changed], lines[changed]))
    while len(frontier):
        if 4 * len(scope) > len(lines):
            return 1 + int(shapely.get_num_geometries(shapely.polygonize(lines)))
        additional = set(previous.tree.query(frontier)[1]) - scope
        if not additional:
            break
        scope.update(additional)
        frontier = lines[list(additional)]
    rows = sorted(scope)
    old = shapely.get_num_geometries(shapely.polygonize(previous.lines[rows]))
    new = shapely.get_num_geometries(shapely.polygonize(lines[rows]))
    return previous.faces + int(new) - int(old)


def _incremental_wp(old, layer, previous):
    graphs = []
    validate_wp_topology_incremental(old.native_data, layer.native_data, before_graph=previous.graph,
                                     _graph_out=graphs)
    if not graphs:
        return _full_wp(layer)
    graph = graphs[0]
    vertices, components = previous.vertices, previous.components
    if any(graph.arc_to_nodes[a] != previous.graph.arc_to_nodes[a] for a in graph.dirty_arcs):
        vertices, components = _components(graph.arc_to_nodes)
    lines, faces = previous.lines, previous.faces
    changed = [a for a in graph.dirty_arcs if graph.arc_points[a] != previous.graph.arc_points[a]]
    if changed:
        lines = lines.copy()
        for aid in changed:
            lines[previous.positions[aid]] = LineString(np.asarray(graph.arc_points[aid]) * previous.factor)
        faces = _face_count(previous, lines, [previous.positions[a] for a in changed])
    return _WPState(graph, lines, previous.positions, previous.factor, vertices, components, faces)


def _audit_arcs(layer, location, old=None, previous=None):
    try:
        state = _incremental_wp(old, layer, previous) if previous else _full_wp(layer)
    except BridgeError as exc:
        if str(exc).startswith('STALE_'):
            raise
        return [_topology('DRC_WP_ARC_TOPOLOGY', 'ERROR', str(exc),
                          'Check native arc ownership and signed walks.', layer, [], location)], None
    graph = state.graph
    euler = state.vertices - len(state.lines) + state.faces
    findings = []
    if graph.orphan_arcs or euler != 1 + state.components:
        ids = [aid for aid, owners in graph.arc_to_regions.items() if not owners]
        findings.append(_topology('DRC_EULER_ANOMALY', 'WARNING',
                                  'Unowned arcs or unexpected planar Euler characteristic.',
                                  'Inspect the arc graph and shared boundaries.', layer, ids, location,
                                  vertices=state.vertices, arcs=len(state.lines), faces=state.faces,
                                  components=state.components, euler=euler))
    return findings, state
