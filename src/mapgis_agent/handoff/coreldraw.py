"""CorelDRAW DXF handoff, SVG preview and independent readback."""

import xml.etree.ElementTree as ET

import ezdxf
from shapely import force_2d

from ..cad.geometry import _geometry as read_dxf_geometry
from ..cad.units import check_text_style, text_height, text_units
from ..foundation import BridgeError
from .layers import _extent, _group_extent, _json, _parts, _strings

CAD_APPID = 'MAPGIS_INTERCHANGE'
SVG = 'http://www.w3.org/2000/svg'


def _cad_entities(space, geometry, record, attrs, height):
    if geometry.geom_type == 'Point':
        if record['text']:
            text = space.add_text(
                record['text'],
                dxfattribs={
                    **attrs,
                    'insert': geometry.coords[0],
                    'height': height,
                    'rotation': record['style'].get('angle') or 0,
                    'style': 'MAPGIS_TEXT',
                },
            )
            return [text]
        return [space.add_point(geometry.coords[0], dxfattribs=attrs)]
    if geometry.geom_type in ('LineString', 'MultiLineString'):
        return [space.add_lwpolyline(part.coords, format='xy', dxfattribs=attrs) for part in _parts(geometry)]
    hatch = space.add_hatch(dxfattribs=attrs)
    for part in _parts(geometry):
        hatch.paths.add_polyline_path(part.exterior.coords, is_closed=True, flags=1)
        for ring in part.interiors:
            hatch.paths.add_polyline_path(ring.coords, is_closed=True)
    return [hatch]


def _svg_feature(group, geometry, record, rgb, height, radius):
    color = '#%02x%02x%02x' % tuple(rgb)
    if geometry.geom_type == 'Point':
        x, y = geometry.coords[0]
        if record['text']:
            # SVG's Y axis points down. Preserve the CAD angle about the anchor.
            attrs = {"font-size": str(height)}
            angle = record["style"].get("angle") or 0.0
            if angle:
                attrs["transform"] = f"rotate({-angle:g} {x} {-y})"
            ET.SubElement(group, "text", x=str(x), y=str(-y), fill=color, **attrs).text = record["text"]
        else:
            ET.SubElement(group, 'circle', cx=str(x), cy=str(-y), r=str(radius), fill=color)
        return
    polygon = geometry.geom_type in ('Polygon', 'MultiPolygon')
    paths = []
    for coordinates in _strings(geometry):
        pairs = ' L '.join(f'{x!r} {-y!r}' for x, y in coordinates)
        paths.append('M ' + pairs + (' Z' if polygon else ''))
    ET.SubElement(
        group,
        'path',
        d=' '.join(paths),
        fill=color if polygon else 'none',
        stroke=color,
        **{'fill-rule': 'evenodd', 'stroke-width': str(radius / 2)},
    )


def _write_cad(folder, layers, contract, styles, palette):
    doc = ezdxf.new('R2013')
    doc.units = {'metre': 6, 'meter': 6, 'millimetre': 4, 'foot': 2}.get(contract['unit'], 0)
    doc.appids.new(CAD_APPID)
    doc.styles.new('MAPGIS_TEXT', dxfattribs={'font': 'simsun.ttc'})
    space = doc.modelspace()
    bounds = _extent(record['geometry'] for layer in layers for record in layer.records)['bounds']
    x0, y0, x1, y1 = bounds
    span = max(x1 - x0, y1 - y0, 1.0)
    pad = span * 0.05
    for layer in layers:
        settings = text_units(layer.crs, layer.map_scale, contract["unit"])
        styles[layer.name].update(settings)
        for record in layer.records:
            if record["text"]:
                # Reserve room even for a single rotated label with zero XY span.
                pad = max(pad, (len(record["text"]) + 1) * text_height(record["style"], settings))
    svg = ET.Element(
        'svg', xmlns=SVG, viewBox=f'{x0 - pad} {-y1 - pad} {x1 - x0 + 2 * pad} {y1 - y0 + 2 * pad}'
    )
    for layer in layers:
        doc.layers.new(layer.name)
        group = ET.SubElement(svg, 'g', id=layer.name)
        for record, style in zip(layer.records, styles[layer.name]['features'], strict=True):
            geometry = force_2d(record['geometry'])
            height = text_height(record["style"], styles[layer.name]) if record["text"] else None
            attrs = {'layer': layer.name, 'true_color': ezdxf.colors.rgb2int(style['rgb'])}
            for entity in _cad_entities(space, geometry, record, attrs, height):
                entity.set_xdata(CAD_APPID, [(1000, str(record['id']))])
            feature = ET.SubElement(group, 'g', **{'data-record': str(record['id'])})
            _svg_feature(feature, geometry, record, style['rgb'], height, span * 0.004)
    doc.saveas(folder / 'mapgis.dxf')
    ET.ElementTree(svg).write(folder / 'preview.svg', encoding='utf-8', xml_declaration=True)
    _json(folder / 'dz-t-0179-2025-colors.json', palette)


def _read_cad(folder, styles):
    doc = ezdxf.readfile(folder / 'mapgis.dxf')
    if doc.audit().errors:
        raise BridgeError('INTERCHANGE_READBACK: invalid DXF structure')
    records = {layer: {} for layer in styles}
    expected = {
        layer: {str(item['record_id']): item for item in entry['features']} for layer, entry in styles.items()
    }
    for entity in doc.modelspace():
        identity = entity.get_xdata(CAD_APPID)[0].value
        layer = entity.dxf.layer
        geometry, text, actual = read_dxf_geometry(entity, None)
        style = expected[layer][identity]
        if text != (style['annotation'] or None) or list(entity.rgb) != style['rgb']:
            raise BridgeError('INTERCHANGE_READBACK: DXF annotation or color differs')
        if text is not None and "text_height_factor" in styles[layer]:
            check_text_style(actual, style["native_style"], styles[layer])
        records[layer].setdefault(identity, []).append(geometry)
    svg = ET.parse(folder / 'preview.svg').getroot()
    if svg.tag != f'{{{SVG}}}svg' or {group.get('id'): len(group) for group in svg} != {
        name: len(records_by_id) for name, records_by_id in records.items()
    }:
        raise BridgeError('INTERCHANGE_READBACK: malformed SVG feature groups')
    return {name: _group_extent(items) for name, items in records.items()}
