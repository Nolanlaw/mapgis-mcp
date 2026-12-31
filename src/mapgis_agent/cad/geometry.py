"""Decode and compare CAD entities in their drawing coordinates."""

import math
from itertools import islice

from ezdxf.path import from_hatch, make_path
from shapely.geometry import LineString, Point, Polygon

from ..foundation import BridgeError


def _points(vertices):
    values = list(islice(vertices, 200002))
    if len(values) > 200000:
        raise BridgeError('DXF_VERTEX_LIMIT')
    result = []
    for v in values:
        xyz = list(v)
        if len(xyz) < 2 or not all(math.isfinite(x) for x in xyz) or len(xyz) > 2 and abs(xyz[2]) > 1e-9:
            raise BridgeError('DXF_2D_REQUIRED: nonzero/nonfinite elevation must not be silently flattened')
        result.append(tuple(xyz[:2]))
    return result


def _path_points(path, tolerance):
    if path.has_curves and tolerance is None:
        raise BridgeError(
            'DXF_CURVE_TOLERANCE: supply positive chord tolerance in the declared DXF source units'
        )
    return _points(path.flattening(tolerance if tolerance is not None else 1e-8, segments=4))


def _geometry(entity, tolerance):
    kind = entity.dxftype()
    text = None
    style = None
    if kind == 'POINT':
        geometry = Point(_points([entity.dxf.location])[0])
    elif kind in {'TEXT', 'MTEXT'}:
        if kind == 'TEXT' and (
            entity.dxf.get('halign', 0)
            or entity.dxf.get('valign', 0)
            or entity.dxf.get('text_generation_flag', 0)
        ):
            raise BridgeError(
                'DXF_TEXT_ALIGNMENT: non-left-baseline or mirrored TEXT needs an explicit layout conversion'
            )
        insert = entity.ocs().to_wcs(entity.dxf.insert) if kind == 'TEXT' else entity.dxf.insert
        geometry = Point(_points([insert])[0])
        text = entity.dxf.text if kind == 'TEXT' else entity.plain_text()
        height = entity.dxf.height if kind == 'TEXT' else entity.dxf.char_height
        if kind == 'MTEXT' and entity.dxf.hasattr('text_direction'):
            raise BridgeError(
                'DXF_MTEXT_DIRECTION: convert the directional layout explicitly before native annotation import'
            )
        style = {
            'height': height,
            'width': height * (entity.dxf.get('width', 1.0) if kind == 'TEXT' else 1.0),
            'angle': entity.dxf.get('rotation', 0.0),
            'font_zh': 1,
            'font_en': 0,
            'color': 1,
        }
    elif kind == 'LINE':
        geometry = LineString(_points([entity.dxf.start, entity.dxf.end]))
    elif kind in {'ARC', 'CIRCLE', 'ELLIPSE', 'SPLINE'}:
        if tolerance is None:
            raise BridgeError('DXF_CURVE_TOLERANCE: supply positive source-unit flattening tolerance')
        geometry = LineString(_points(entity.flattening(tolerance)))
    elif kind in {'LWPOLYLINE', 'POLYLINE'}:
        if kind == 'POLYLINE' and (entity.is_polygon_mesh or entity.is_poly_face_mesh):
            raise BridgeError('DXF_2D_REQUIRED')
        geometry = LineString(_path_points(make_path(entity), tolerance))
    elif kind == 'HATCH':
        if entity.dxf.hatch_style != 0:
            raise BridgeError('DXF_HATCH_STYLE: only normal nested-boundary semantics are currently verified')
        geometry = Polygon()
        for path in from_hatch(entity):
            points = _path_points(path, tolerance)
            if len(points) < 4 or points[0] != points[-1]:
                raise BridgeError('DXF_HATCH_CLOSED_BOUNDARY')
            polygon = Polygon(points)
            if not polygon.is_valid or polygon.is_empty:
                raise BridgeError('DXF_INVALID_HATCH')
            geometry = geometry.symmetric_difference(polygon)
        if geometry.geom_type not in {'Polygon', 'MultiPolygon'}:
            raise BridgeError('DXF_INVALID_HATCH')
    else:
        raise BridgeError('DXF_UNSUPPORTED_ENTITY: ' + kind)
    if geometry.is_empty or not geometry.is_valid:
        raise BridgeError('DXF_INVALID_GEOMETRY')
    return geometry, text, style


def _geometry_same(a, b):
    # HATCH ring assembly can rotate a closed ring or omit a collinear vertex.
    # Exact GEOS topological equality proves the same boundary/holes without
    # increasing any coordinate tolerance. The bound sidecar retains vertices.
    if a.equals(b):
        return True
    if a.geom_type in {'MultiPoint', 'MultiLineString', 'MultiPolygon'} and len(a.geoms) == 1:
        a = a.geoms[0]
    if b.geom_type in {'MultiPoint', 'MultiLineString', 'MultiPolygon'} and len(b.geoms) == 1:
        b = b.geoms[0]
    tolerance = max(1e-8, max(abs(v) for v in (*a.bounds, *b.bounds)) * 1e-14)
    return a.equals_exact(b, tolerance, normalize=True)
