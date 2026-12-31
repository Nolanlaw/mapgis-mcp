"""Planar WL records for section and column project drawings."""
from shapely import get_parts, unary_union
from shapely.geometry import LineString, mapping, shape

from .._vector_ops import _attribute_noded_segments


def _open_edges(edge):
    # A ring has no endpoints in DE-9IM. A junction on its start vertex
    # must be a genuine endpoint of both native records.
    if not edge.is_closed:
        return (edge,)
    middle = len(edge.coords) // 2
    return LineString(edge.coords[:middle + 1]), LineString(edge.coords[middle:])


def chart_linework(collection):
    """Node junctions once and keep the top stroke on coincident chart edges."""
    rows = collection['features']
    lines = [shape(row['geometry']) for row in rows]
    edges = get_parts(unary_union(lines))
    owners = _attribute_noded_segments(edges, lines)
    features, shared = [], {}
    for edge, indices in zip(edges, owners, strict=True):
        # Later strokes (e.g. assay curves over track frames) are drawn on
        # top. Preserve all contributing records in the project report.
        visible = rows[max(indices)]
        for segment in _open_edges(edge):
            identity = str(len(features) + 1)
            features.append({**visible, 'id': identity, 'geometry': mapping(segment)})
            if len(indices) > 1:
                shared[identity] = [{key: rows[i][key] for key in ('id', 'properties', 'style')}
                                    for i in sorted(indices)]
    return {**collection, 'features': features}, shared
