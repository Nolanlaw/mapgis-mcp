"""Resolve explicit feature colors, palette overrides and geological codes."""

import re
from itertools import repeat
from pathlib import Path

import pandas as pd

from ..foundation import BridgeError
from .layers import _load_json

_DEFAULT_RGB = (64, 64, 64)
_GEOLOGY_FIELDS = (
    'code',
    'strata',
    'lith',
    '岩性',
    'stratigraphic_code',
    'sf_code',
    '地层代号',
    '地层代码',
    '地层',
    'lithology_code',
    'lith_code',
    'lithology',
    '岩性代码',
)


def _palette():
    rules = _load_json(Path(__file__).parents[1] / 'data' / 'standards' / 'cartography-rules-v1.json')
    entries = {}
    for code, row in rules['codes'].items():
        entries[code] = {'name': row['name']}
        if 'recommended_rgb' not in row:
            continue
        cmyk = row['color_codes'][0]
        channels = dict(re.findall(r'([CMYK])(\d+)', cmyk))
        entries[code].update(
            rgb=row['recommended_rgb'],
            cmyk_code=cmyk,
            cmyk_percent=[int(channels.get(channel, 0)) for channel in 'CMYK'],
        )
    return {'standard': 'DZ/T 0179-2025', 'reference': rules['palette_reference'], 'entries': entries}


def _rgb(value):
    if isinstance(value, str):
        if not value.strip():
            return None
        try:
            value = [int(part.strip()) for part in value.split(',')]
        except ValueError as exc:
            raise BridgeError('INTERCHANGE_STYLE: RGB requires three integer channels') from exc
    if value is None or (not isinstance(value, (tuple, list)) and pd.isna(value)):
        return None
    if (
        not isinstance(value, (tuple, list))
        or len(value) != 3
        or not all(type(v) is int and 0 <= v <= 255 for v in value)
    ):
        raise BridgeError('INTERCHANGE_STYLE: RGB requires three integer channels')
    return tuple(value)


def _class_value(value):
    if pd.isna(value):
        return None
    text = str(value)
    return text if text.strip() else None


def _matching_columns(data, candidates, field_map=None):
    """Look up native names in priority order, retaining the exported field spelling."""
    names = {name.casefold(): name for name in data.columns if field_map is None or name in field_map}
    for candidate in candidates:
        if candidate in names:
            name = names[candidate]
            yield name, data[name].tolist()


def _geology_column(data, field_map=None):
    for name, values in _matching_columns(data, _GEOLOGY_FIELDS, field_map):
        codes = list(map(_class_value, values))
        if any(codes):
            return name, codes
    return None, repeat(None, len(data))


def _standard_rgb(palette, code):
    row = palette.get(code, {})
    return tuple(row.get('recommended_rgb', row.get('rgb', _DEFAULT_RGB)))


def _layer_styles(layers, metadata, palette):
    result = {}
    colors = metadata.get('colors', {})
    for layer in layers:
        data = layer.data_frame
        _, codes = _geology_column(data)
        _, rgbs = next(_matching_columns(data, ('rgb',)), (None, repeat(None, len(data))))
        _, color_ids = next(_matching_columns(data, ('fill_color', 'color')), (None, repeat(None, len(data))))
        features = []
        for rid, style, text, code, value, attribute_id in zip(
            layer.ids, layer.styles, layer.texts, codes, rgbs, color_ids, strict=True
        ):
            if colors:
                # Native style frames may represent an integer Slib index as a float.
                index = style.get('fill_color', style.get('color'))
                for key in (index, attribute_id, code):
                    if key is None:
                        continue
                    normalized = int(key) if isinstance(key, float) and key.is_integer() else key
                    if str(key) in colors or str(normalized) in colors:
                        value = colors.get(str(key), colors.get(str(normalized)))
                        break
            rgb = _rgb(value)
            features.append(
                {
                    'record_id': rid,
                    'native_style': style,
                    'annotation': text,
                    'rgb': rgb or _standard_rgb(palette, code),
                    'explicit_rgb': rgb is not None,
                }
            )
        result[layer.name] = {'kind': layer.kind, 'source': layer.source, 'features': features}
    return result
