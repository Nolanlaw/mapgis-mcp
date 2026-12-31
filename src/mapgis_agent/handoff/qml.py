"""QGIS categorized symbols and their corresponding GeoPackage fields."""

import xml.etree.ElementTree as ET

from ..foundation import BridgeError
from .styles import (
    _DEFAULT_RGB,
    _class_value,
    _geology_column,
    _matching_columns,
    _standard_rgb,
)


def _map_native_color(frame, names, layer_style):
    """Expose a native style column only when its index unambiguously selects a color."""
    if any(name.casefold() in ('fill_color', 'color') for name in names):
        return
    features = layer_style['features']
    if all(item['rgb'] == features[0]['rgb'] for item in features):
        return
    if _geology_column(frame, names)[0] is not None:
        return
    field = 'fill_color' if layer_style['kind'] == 'POLYGON' else 'color'
    indices = []
    colors = {}
    for item in features:
        index = item['native_style'].get(field)
        if index is None or int(index) != index or colors.setdefault(index, item['rgb']) != item['rgb']:
            return
        indices.append(int(index))
    frame[field] = indices
    names[field] = field


def _qml_symbol(symbols, kind, index, rgb):
    symbol_type, layer_class, options = {
        'POINT': ('marker', 'SimpleMarker', {'size': '2.5'}),
        'LINE': ('line', 'SimpleLine', {'line_width': '0.46'}),
        'POLYGON': ('fill', 'SimpleFill', {'outline_color': '80,80,80,255', 'outline_width': '0.26'}),
    }[kind]
    symbol = ET.SubElement(
        symbols, 'symbol', type=symbol_type, name=str(index), alpha='1', clip_to_extent='1'
    )
    layer = ET.SubElement(symbol, 'layer', {'class': layer_class, 'enabled': '1', 'locked': '0', 'pass': '0'})
    values = ET.SubElement(layer, 'Option', type='Map')
    color = 'line_color' if kind == 'LINE' else 'color'
    ET.SubElement(values, 'Option', name=color, type='QString', value=','.join(map(str, (*rgb, 255))))
    for key, value in options.items():
        ET.SubElement(values, 'Option', name=key, type='QString', value=value)


def _code_classes(data, names, features, palette, name, codes):
    # A single explicit swatch overrides the class default. Multiple explicit
    # swatches need a field that also encodes the resolved per-feature color.
    overrides = {}
    for code, feature in zip(codes, features, strict=True):
        if code is not None and feature["explicit_rgb"]:
            overrides.setdefault(code, set()).add(tuple(feature["rgb"]))
    conflicts = {code for code, colors in overrides.items() if len(colors) > 1}
    defaults = {code: next(iter(colors)) for code, colors in overrides.items() if len(colors) == 1}
    classes = {}
    if not conflicts:
        for code in dict.fromkeys(codes):
            if code is not None:
                classes[code] = defaults.get(code, _standard_rgb(palette, code))
        return names[name], classes

    field = "_mapgis_class"
    used = {key.casefold() for key in data}
    while field.casefold() in used:
        field = "_" + field
    values = []
    for code, feature in zip(codes, features, strict=True):
        if code is None:
            values.append(None)
            continue
        rgb = defaults.get(code, tuple(feature["rgb"]))
        # Always include the RGB suffix to avoid collisions with literal codes.
        key = code + " #%02X%02X%02X" % rgb
        classes[key] = rgb
        values.append(key)
    data[field] = values
    names[field] = field
    return field, classes


def _qml_classes(data, field_map, features, palette):
    name, codes = _geology_column(data, field_map)
    if name is not None:
        return _code_classes(data, field_map, features, palette, name, codes)
    for name, values in _matching_columns(data, ('fill_color', 'color'), field_map):
        classes = {}
        for value, feature in zip(values, features, strict=True):
            code = _class_value(value)
            if code is not None:
                classes.setdefault(code, tuple(feature['rgb']))
        if len(set(classes.values())) > 1:
            return field_map[name], classes
    return None, {}


def _qml(path, kind, layer_style, frame, names, palette):
    """Populate the renderer field before the GeoPackage schema is frozen."""
    qgis = ET.Element("qgis", styleCategories="Symbology")
    features = layer_style["features"]
    rgb = features[0]["rgb"]
    field, classes = _qml_classes(frame, names, features, palette)
    if not classes:
        renderer = ET.SubElement(qgis, 'renderer-v2', type='singleSymbol')
        _qml_symbol(ET.SubElement(renderer, 'symbols'), kind, 0, rgb)
    else:
        renderer = ET.SubElement(
            qgis, 'renderer-v2', type='categorizedSymbol', attr=field, symbollevels='0', enableorderby='0'
        )
        categories = ET.SubElement(renderer, 'categories')
        symbols = ET.SubElement(renderer, 'symbols')
        for index, (code, color) in enumerate(sorted(classes.items())):
            name = palette.get(code, {}).get('name')
            label = f'{code} ({name})' if name else code
            ET.SubElement(categories, 'category', value=code, label=label, symbol=str(index), render='true')
            _qml_symbol(symbols, kind, index, color)
        ET.SubElement(categories, 'category', value='', label='其他', symbol=str(len(classes)), render='true')
        _qml_symbol(symbols, kind, len(classes), _DEFAULT_RGB)
    ET.ElementTree(qgis).write(path, encoding='utf-8', xml_declaration=True)


def _check_qml(path, columns):
    renderer = ET.parse(path).getroot().find('renderer-v2')
    if renderer is None:
        raise BridgeError('INTERCHANGE_READBACK: missing QML renderer')
    if renderer.get('type') == 'categorizedSymbol':
        if renderer.get('attr') not in columns:
            raise BridgeError('INTERCHANGE_READBACK: QML classification field missing from GeoPackage')
        categories = renderer.findall('./categories/category')
        symbols = renderer.findall('./symbols/symbol')
        ids = {symbol.get('name') for symbol in symbols}
        if (
            not categories
            or not symbols
            or not all(ids)
            or len(ids) != len(symbols)
            or any(category.get('symbol') not in ids for category in categories)
        ):
            raise BridgeError('INTERCHANGE_READBACK: invalid QML categories or symbol references')
