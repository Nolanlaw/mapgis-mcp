"""Bidirectional legend checks and scoped color-standard exceptions."""
from dataclasses import dataclass
import json
import math
from pathlib import Path
import re

import numpy as np

from ..foundation import BridgeError, file_sha256, scalar, sha
from .cache import _DRC_LEGEND_CACHE, _cached, _remember
from .changes import _positions
from .layers import _coords, _finding
from .merge import _public_findings
from .rules import CODE_FIELDS, COLOR_FIELDS, LVS_FIELDS


def _token(value):
    return str(value).strip() or None if value is not None else None


def _rgb(value):
    if value is None:
        return None
    if isinstance(value, str) and re.fullmatch(r'#[a-fA-F0-9]{6}', value):
        return tuple(bytes.fromhex(value[1:]))
    if isinstance(value, (list, tuple)) and len(value) == 3 and all(type(v) is int and 0 <= v <= 255 for v in value):
        return tuple(value)
    raise BridgeError('INVALID_TOOL_ARGUMENTS: RGB requires three byte values or #RRGGBB')


def _first(mapping, keys):
    return next((value for key in keys if (value := _token(mapping.get(key))) is not None), None)


def _first_column(columns, index):
    for values in columns:
        token = _token(scalar(values[index]))
        if token is not None:
            return token
    return None


def _legend_sources(legend_items, slib_path, root):
    items = list(legend_items or [])
    palette, exceptions = {}, []
    membership = legend_items is not None
    if slib_path is None:
        return items, palette, exceptions, membership
    path = Path(slib_path).resolve(strict=True)
    manifest = path / 'legend_items.json' if path.is_dir() else path
    if manifest.suffix.lower() == '.json' and manifest.is_file():
        spec = json.loads(manifest.read_text(encoding='utf8'))
        if isinstance(spec, list):
            spec = {'legend_items': spec}
        if not isinstance(spec, dict):
            raise BridgeError('INVALID_TOOL_ARGUMENTS: expected a legend manifest')
        items.extend(spec.get('legend_items', []))
        membership |= 'legend_items' in spec
        palette.update({str(key): _rgb(rgb) for key, rgb in spec.get('palette', {}).items()})
        exceptions.extend(spec.get('exceptions', []))
    if path.suffix.lower() == '.cln':
        if root is None:
            raise BridgeError('INVALID_TOOL_ARGUMENTS: CLN inspection requires a configured root')
        from ..native_legend import native_legend_info
        items.extend(native_legend_info(Path(root), str(path), file_sha256(path))['items'])
        membership = True
    elif path.is_dir() or path.name.lower() == 'pcolor.lib':
        library = path / 'pcolor.lib' if path.is_dir() else path
        if library.is_file():
            from ..symbol_library import _colors
            for index, record in enumerate(_colors(library.read_bytes())):
                k, c, m, y = record[:4]
                if max(k, c, m, y) <= 100 and not any(record[4:6]):
                    palette.setdefault(str(index), tuple(round(255 * (1 - ch / 100) * (1 - k / 100))
                                                         for ch in (c, m, y)))
    elif not (manifest.is_file() and manifest.suffix.lower() == '.json'):
        raise BridgeError('INVALID_TOOL_ARGUMENTS: Slib folder, palette, CLN or legend JSON required')
    return items, palette, exceptions, membership


def _declarations(items):
    declared = {}
    for item in items:
        number = _first(item, ('color_no', 'color_id', 'color')) or _first(item.get('style', {}), ('fill_color', 'color'))
        code = _first(item, ('code', 'strata', 'lith'))
        key = ('code', code) if code is not None else ('color', number)
        if key[1] is None or key in declared:
            raise BridgeError('INVALID_TOOL_ARGUMENTS: legend identities must be present and unique')
        declared[key] = number, _token(item.get('color_code')), _rgb(item.get('rgb'))
    return declared


@dataclass(frozen=True)
class _Legend:
    declared: dict
    palette: dict
    rules: dict
    exceptions: list
    membership: bool

    def exempt(self, rule, code, number, layer):
        return any(entry.get('reason') and entry.get('rule_id', 'LVS_STANDARD_DEVIATION') == rule
                   and {'code', 'color', 'file'}.intersection(entry)
                   and (entry.get('code') is None or _token(entry['code']) == code)
                   and (entry.get('color') is None or _token(entry['color']) == number)
                   and (entry.get('file') is None or layer and str(entry['file']) in {layer.path.name, str(layer.path)})
                   for entry in self.exceptions)

    def deviation(self, code, number, designator, rgb, layer=None, rid=None, geom=None, mismatch=None):
        rule = self.rules['codes'].get(code)
        message, distance, severe = mismatch, None, False
        if code is not None and rule is None:
            message = message or 'Code is outside the bundled reference set.'
        elif rule:
            if designator is not None and rule.get('color_codes') and designator not in rule['color_codes']:
                message = message or 'Color designator differs from the reference set.'
            recommended = rule.get('recommended_rgb')
            ranges = rule.get('rgb') or ([(recommended, recommended)] if recommended else [])
            if rgb is not None and ranges and not _allowed(rgb, ranges):
                message = message or 'RGB differs from the reference set.'
                if recommended:
                    distance = math.dist(rgb, recommended)
                    severe = distance > 200
        if not message or self.exempt('LVS_STANDARD_DEVIATION', code, number, layer):
            return None
        details = {}
        if severe:
            message = f'Severe color deviation for {code}: RGB distance {distance:.1f} exceeds 200.'
            details.update(severe_color_deviation=True, rgb_distance=distance)
        return _finding('LVS_STANDARD_DEVIATION', 'lvs', 'ERROR' if severe else 'WARNING', message,
                        'Check project palette and standard, or document a scoped exception.',
                        layer, [rid] if rid is not None else [], _coords(geom), code=code, color_no=number, **details)

    def cache_key(self, layer, signature):
        scoped = tuple(i for i, entry in enumerate(self.exceptions) if entry.get('file') is not None
                       and str(entry['file']) in {layer.path.name, str(layer.path)})
        return layer.digest, signature, scoped


def _allowed(rgb, ranges):
    return any(all(lo <= channel <= hi for channel, lo, hi in zip(rgb, low, high))
               for low, high in ranges)


def _color_columns(layer):
    style = getattr(layer.reader, layer.kind.lower() + '_params')
    return [style[key].to_numpy() for key in ('fill_color', 'color') if key in style]


def _previous_rows(layer, colors, history, key):
    if not history or id(layer) not in history:
        return {}, {}, range(len(layer.ids))
    old, _, changes = history[id(layer)]
    previous = _cached(_DRC_LEGEND_CACHE, (old.digest, *key[1:]))
    if previous is None:
        return {}, {}, range(len(layer.ids))
    keys, events = (part.copy() for part in previous)
    dirty = changes.all_ids
    # Style-only edits need no spatial invalidation but can affect LVS.
    for a, b in zip(_color_columns(old), colors, strict=True):
        if old.ids == layer.ids:
            dirty.update(layer.ids[i] for i in np.flatnonzero(a != b))
        else:
            index = old.snapshot.id_to_row
            dirty.update(r for i, r in enumerate(layer.ids) if r in index and a[index[r]] != b[i])
    for rid in dirty:
        keys.pop(rid, None)
        events.pop(rid, None)
    return keys, events, _positions(layer, dirty)


def _layer_lvs(layer, legend, signature, history):
    cache_key = legend.cache_key(layer, signature)
    style_colors = _color_columns(layer)
    keys, events, indices = _previous_rows(layer, style_colors, history, cache_key)
    declared = legend.declared
    attrs = {k.upper(): col for k, col in zip(layer.snapshot.attr_columns, layer.snapshot._attribute_arrays)
             if k.upper() in LVS_FIELDS}
    codes = [attrs[key] for key in CODE_FIELDS if key in attrs]
    colors = [attrs[key] for key in COLOR_FIELDS if key in attrs] + style_colors
    rgb_values, designators = attrs.get('RGB'), attrs.get('COLOR_CODE')
    for index in indices:
        rid, geom = layer.ids[index], layer.geometries[index]
        code = _first_column(codes, index)
        number = _first_column(colors, index)
        if code is None and number is None:
            continue
        key = ('code', code) if code is not None else ('color', number)
        if key not in declared and ('color', number) in declared:
            key = ('color', number)
        keys[rid] = key
        if legend.membership and key not in declared and not legend.exempt('LVS_MISSING_LEGEND', code, number, layer):
            events[rid] = [_finding('LVS_MISSING_LEGEND', 'lvs', 'ERROR', 'Mapped unit is missing from the legend.',
                                    'Add the unit to the project legend.', layer, [rid], _coords(geom),
                                    code=code, color_no=number)]
        declared_number, _, legend_rgb = declared.get(key, (None, None, None))
        rgb = _rgb(scalar(rgb_values[index])) if rgb_values is not None else None
        rgb = rgb or legend.palette.get(number)
        designator = _token(scalar(designators[index])) if designators is not None else None
        message = None
        if declared_number is not None and number is not None and declared_number != number:
            message = 'Map and legend color indices disagree.'
        if rgb is not None and legend_rgb is not None and rgb != legend_rgb:
            message = 'Map and legend RGB values disagree.'
        if finding := legend.deviation(code, number, designator, rgb, layer, rid, geom, message):
            events.setdefault(rid, []).append(finding)

    size = 256 * len(keys) + 2048 * len(events)
    return _remember(_DRC_LEGEND_CACHE, cache_key, (keys, events), size)


def _lvs(layers, items, palette, rules, exceptions, membership, history=None):
    declared = _declarations(items)
    legend = _Legend(declared, palette, rules, exceptions, membership)
    signature = sha(repr((declared, palette, rules, exceptions, membership)).encode())
    observed = set()
    for layer in layers:
        keys, events = _layer_lvs(layer, legend, signature, history)
        observed.update(keys.values())
        yield from _public_findings((v for r in sorted(events) for v in events[r]), layer)
    for (kind, identity), (number, designator, rgb) in declared.items():
        code = identity if kind == 'code' else None
        if (kind, identity) not in observed and not legend.exempt('LVS_UNUSED_LEGEND', code, number, None):
            yield _finding('LVS_UNUSED_LEGEND', 'lvs', 'WARNING', 'Declared unit is absent from the map.',
                           'Verify layer selection or remove the unused legend entry.', code=code, color_no=number)
        if finding := legend.deviation(code, number, designator, rgb or palette.get(number)):
            yield finding
