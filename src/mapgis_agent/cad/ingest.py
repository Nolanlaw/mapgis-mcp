"""DXF selection, clipping, native conversion and exact layer restoration."""

import copy
import json
import math
import shutil
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from shapely.affinity import scale
from shapely.geometry import mapping, shape

from ..artifacts import begin_bundle, fail_bundle, finish_bundle
from ..creation import PARAMS, REGION_INDEX_FIELDS, prepare_creation
from ..foundation import BridgeError, file_sha, json_text
from ..io.crs_sidecar import (
    explicit_crs,
    rebuild_crs_sidecar_for_output,
    sidecar_path,
    write_crs_sidecar,
)
from .geometry import _geometry, _geometry_same
from .layout import _clipped_parts, _layout, _layout_entities
from .models import KINDS, UNITS, DxfImportParameters
from .source import _document, _members
from .units import _factor, _unit, text_units


def _check_template(p, template):
    outlined = p.text_mode == 'outline'
    if outlined and (not p.font_bindings or p.kind == 'point'):
        raise BridgeError(
            'DXF_FONT_BINDING: outline mode needs explicit font_bindings and line/polygon output'
        )
    if not outlined and p.font_bindings is not None:
        raise BridgeError('DXF_FONT_BINDING: bindings require text_mode=outline')
    value = template.get('map_scale')
    if (
        not {'name', 'crs', 'map_scale'} <= set(template) <= {'name', 'crs', 'map_scale', 'style'}
        or type(value) not in (int, float)
        or not math.isfinite(value)
        or value <= 0
    ):
        raise BridgeError(
            'DXF_NATIVE_TEMPLATE: name, crs and positive map_scale required; optional style only'
        )


def _selected_layout(path, p, template):
    doc = _document(path)
    layout = _layout(doc, p.layout)
    layers = {e.dxf.layer for e in layout}
    if len(set(p.layers)) != len(p.layers) or not set(p.layers) <= layers:
        raise BridgeError('DXF_LAYER_SELECTION')
    paper = layout.name != 'Model'
    if p.compose_viewports:
        model_layers = {entity.dxf.layer for entity in doc.modelspace()}
        if not paper:
            raise BridgeError('DXF_VIEWPORT_LAYOUT: viewport composition requires a selected paper layout')
        if (
            not p.viewport_model_layers
            or len(set(p.viewport_model_layers)) != len(p.viewport_model_layers)
            or not set(p.viewport_model_layers) <= model_layers
        ):
            raise BridgeError('DXF_VIEWPORT_LAYERS: explicitly select existing modelspace root-entity layers')
    elif p.viewport_model_layers is not None:
        raise BridgeError('DXF_VIEWPORT_LAYERS: viewport_model_layers requires compose_viewports=true')
    if paper:
        if not p.paper_coordinate_units_confirmed:
            raise BridgeError(
                'DXF_PAPER_UNITS: explicitly confirm source_units as the selected paper drawing coordinates; plot setup is not inferred as geometry units'
            )
        if template['crs'].get('kind') != 'local':
            raise BridgeError(
                'DXF_PAPER_FRAME: paper drawing coordinates require a separate explicit local frame, not an inferred Earth CRS'
            )
    elif doc.units != UNITS[p.source_units][0]:
        raise BridgeError('DXF_UNIT_CONTEXT: explicit source_units must match the DXF header')
    return layout, paper


def _witness(path, expected_sha256, p, template, advanced):
    witness = None
    sidecar = path.with_name(path.name + ".json")
    if sidecar.is_file() and p.restore_bound_metadata:
        witness = json.loads(sidecar.read_text(encoding='utf8'))
        if witness.get('schema') != 'mapgis-agent/dxf/1' or witness.get('dxf_sha256') != expected_sha256:
            raise BridgeError(
                'DXF_SIDECAR_MISMATCH: changed CAD drawings require explicit restore_bound_metadata=false and lose original native metadata'
            )
        if advanced:
            raise BridgeError(
                'DXF_BOUND_LAYOUT: block/layout conversion requires restore_bound_metadata=false; exact original snapshot restoration is the unchanged modelspace workflow'
            )
        a = explicit_crs(witness['crs'])
        b = explicit_crs(template['crs'])
        if (
            (a is None) != (b is None)
            or a is None
            and witness['crs'] != template['crs']
            or a is not None
            and not a.equals(b)
        ):
            raise BridgeError('DXF_COORDINATE_FRAME')
    return witness


def _new_feature(entity, origin, index, clip, part_index, text, style, height_factor):
    entity_type = entity.dxftype()
    feature = {
        'type': 'Feature',
        'properties': {
            'ID': index,
            'CAD_LAYER': origin['effective_layer'] if origin else entity.dxf.layer,
            'CAD_TYPE': entity_type,
            'CAD_HANDLE': origin['origin_handle'] if origin else entity.dxf.handle,
        },
    }
    if origin:
        feature['properties'].update(CAD_ROOT=origin['root_handle'], CAD_VKEY=origin['virtual_key'])
    if origin and 'viewport_handle' in origin:
        feature['properties']['CAD_VIEW'] = origin['viewport_handle']
    if origin and 'source_text' in origin:
        feature['properties']['CAD_TYPE'] = origin['source_type']
        feature['properties']['CAD_TPART'] = origin['text_part']
        try:
            encoded = origin['source_text'].encode('gbk')
        except UnicodeEncodeError:
            encoded = None
        if encoded is not None and len(encoded) <= 240:
            feature['properties']['CAD_TEXT'] = origin['source_text']
    if clip is not None:
        feature['properties']['CAD_PART'] = part_index
    if text is not None:
        native_style = {
            **style,
            "height": style["height"] * height_factor,
            "width": style["width"] * height_factor,
        }
        feature.update(text=text, style=native_style)
    return feature


@dataclass
class _Selection:
    features: list
    identity: list
    curves: int
    selected_counts: Counter
    ignored_counts: Counter
    selected_records: list
    expansion: dict


def _select(layout, p, witness, factor, template):
    # Without a bound original, recover paper millimetres from model heights.
    context = text_units(explicit_crs(template["crs"]), template["map_scale"], p.source_units)
    height_factor = factor / context["text_height_factor"]
    features = []
    identity = []
    curves = 0
    selected_counts = Counter()
    ignored_counts = Counter()
    selected_records = []
    stream, expansion = _layout_entities(layout, p)
    for entity, origin, clip in stream:
        entity_type = entity.dxftype()
        if entity_type not in KINDS:
            raise BridgeError(
                'DXF_UNSUPPORTED_ENTITY: '
                + entity_type
                + ' in selected layer; choose other layers or convert explicitly'
            )
        if KINDS[entity_type] != p.kind:
            ignored_counts[entity_type] += 1
            continue
        geometry, text, style = _geometry(entity, p.curve_tolerance)
        if clip is not None and text is not None:
            raise BridgeError(
                'DXF_CLIPPED_TEXT: text anchors cannot prove glyph extents; use a separately verified outline conversion'
            )
        if (
            entity_type in {'ARC', 'CIRCLE', 'ELLIPSE', 'SPLINE'}
            or entity_type in {'LWPOLYLINE', 'POLYLINE'}
            and entity.has_arc
        ):
            curves += 1
        record = witness['entities'].get(entity.dxf.handle) if witness else None
        if witness and record is None:
            raise BridgeError('DXF_SIDECAR_ENTITY_MISSING')
        for part_index, part in enumerate(_clipped_parts(geometry, clip, p.kind, expansion['clipping']), 1):
            part = scale(part, xfact=factor, yfact=factor, origin=(0, 0))
            if record:
                feature = copy.deepcopy(record['feature'])
                if not _geometry_same(shape(feature['geometry']), part) or feature.get('text') != text:
                    raise BridgeError('DXF_BOUND_GEOMETRY_DIFF')
                selected_records.append(record)
            else:
                feature = _new_feature(
                    entity, origin, len(features) + 1, clip, part_index, text, style, height_factor
                )
            if len(features) >= p.max_expanded_entities:
                raise BridgeError('DXF_EXPANDED_ENTITY_LIMIT: clipped output record budget exceeded')
            feature.update(
                id=str(len(features) + 1), geometry=feature['geometry'] if record else mapping(part)
            )
            features.append(feature)
            selected_counts[entity_type] += 1
            identity.append(
                {
                    'handle': origin['origin_handle'] if origin else entity.dxf.handle,
                    'output_record_id': len(features),
                    'source_record_id': record['feature']['id'] if record else None,
                    'source_native_file': record['source']['path'] if record else None,
                }
            )
            if origin:
                identity[-1].update(origin)
            if clip is not None:
                identity[-1]['clip_part'] = part_index
    ignored_counts.update(expansion['excluded_nonselected_block_entities'])
    if not features:
        raise BridgeError('DXF_NO_SELECTED_GEOMETRY')
    return _Selection(
        features, identity, curves, selected_counts, ignored_counts, selected_records, expansion
    )


def _restoration(path, witness, selection, template, p):
    selected_records, identity, features = selection.selected_records, selection.identity, selection.features
    native_snapshot = None
    if witness and witness.get('native_snapshots'):
        snapshot_names = {record['source']['snapshot_name'] for record in selected_records}
        if len(snapshot_names) != 1:
            raise BridgeError(
                'DXF_BOUND_LAYER_RESTORE: restore one complete original native layer per request; use standard import explicitly to merge'
            )
        name = next(iter(snapshot_names))
        entry = next(v for v in witness['native_snapshots'] if v['name'] == name)
        if [int(v['feature']['id']) for v in selected_records] != entry['physical_record_ids']:
            raise BridgeError(
                'DXF_BOUND_LAYER_RESTORE: selection must retain the complete original native layer'
            )
        if (
            template.get('style')
            or entry['map_scale'] not in (None, 0)
            and not math.isclose(template.get('map_scale', 0), entry['map_scale'], rel_tol=0, abs_tol=1e-9)
        ):
            raise BridgeError(
                'DXF_BOUND_TEMPLATE: exact layer restoration retains original scale/styles; choose restore_bound_metadata=false for standard conversion'
            )
        native_snapshot = path.parent / name
        for item, record in zip(identity, selected_records):
            item['output_record_id'] = int(record['feature']['id'])
    else:
        native_kind = {'point': 'POINT', 'line': 'LINE', 'polygon': 'POLYGON'}[p.kind]
        for feature in features:
            extra = set(feature.get('style', {})) - PARAMS[native_kind]
            if extra - (REGION_INDEX_FIELDS if p.kind == 'polygon' else set()):
                raise BridgeError(
                    'DXF_NATIVE_STYLE_PROFILE: unsupported native graphic fields ' + ','.join(sorted(extra))
                )
            feature['style'] = {k: v for k, v in feature.get('style', {}).items() if k in PARAMS[native_kind]}
    return native_snapshot


def _write_native(target, native_snapshot, selection, template, stage):
    if native_snapshot:
        shutil.copyfile(native_snapshot, target)
        digest = file_sha(target)
        if digest != file_sha(native_snapshot):
            raise BridgeError("DXF_SNAPSHOT_CHANGED")
        contract = selection.selected_records[0]["source"].get("crs_sidecar")
        if contract is not None:
            if contract["file_sha256"] != digest:
                raise BridgeError("DXF_SNAPSHOT_CHANGED")
            write_crs_sidecar(target, rebuild_crs_sidecar_for_output(contract, target, digest))
    else:
        from ..core import Bridge

        encoder = Bridge(stage / "encoder")
        prepare_creation(
            encoder, {"type": "FeatureCollection", "features": selection.features}, template, "native"
        )
        made = Path(encoder.apply("native")["output"])
        shutil.copyfile(made, target)
        if sidecar_path(made).is_file():
            shutil.copyfile(sidecar_path(made), sidecar_path(target))


def _import_payload(path, expected_sha256, members, p, template, advanced, composition, outlined):
    sources = [{'file': str(path.parent / k), 'sha256': v} for k, v in members.items()]
    if outlined:
        sources.extend(
            {'file': str(Path(v.file).resolve(strict=True)), 'sha256': v.expected_sha256}
            for v in p.font_bindings
        )
    excluded_parameters = (
        set()
        if advanced
        else {
            'layout',
            'expand_blocks',
            'paper_coordinate_units_confirmed',
            'max_expanded_entities',
            'max_block_depth',
        }
    )
    if not composition:
        excluded_parameters |= {'apply_block_clipping', 'compose_viewports', 'viewport_model_layers'}
    if not outlined:
        excluded_parameters |= {'text_mode', 'font_bindings'}
    serialized = p.model_dump(exclude=excluded_parameters)
    payload = {
        'operation': 'exchange.dxf_import',
        'file': str(path),
        'expected_sha256': expected_sha256,
        'expected_members': members,
        'parameters': serialized,
        'template': template,
        'dxf_protocol': 5 if outlined else 4 if composition else 3 if advanced else 2,
    }
    return payload, sources


def prepare_dxf_import(bridge, file, expected_sha256, expected_members, parameters, template, request_id):
    p = (
        parameters
        if isinstance(parameters, DxfImportParameters)
        else DxfImportParameters.model_validate(parameters)
    )
    _check_template(p, template)
    path = Path(file).resolve(strict=True)
    members = _members(path)
    if members[path.name] != expected_sha256:
        raise BridgeError('STALE_SOURCE')
    if members != expected_members:
        raise BridgeError('STALE_DXF_MEMBER: inspect dxf_source_info and pass all members')
    if (
        template.get('name', '').lower().endswith({'point': '.wt', 'line': '.wl', 'polygon': '.wp'}[p.kind])
        is False
    ):
        raise BridgeError('DXF_NATIVE_KIND')
    layout, paper = _selected_layout(path, p, template)
    outlined = p.text_mode == "outline"
    composition = p.apply_block_clipping or p.compose_viewports
    advanced = paper or p.expand_blocks or composition or outlined
    factor = _factor(UNITS[p.source_units][1], _unit(template["crs"]))
    witness = _witness(path, expected_sha256, p, template, advanced)
    selection = _select(layout, p, witness, factor, template)
    native_snapshot = _restoration(path, witness, selection, template, p)
    payload, sources = _import_payload(
        path, expected_sha256, members, p, template, advanced, composition, outlined
    )
    stage, receipt, new = begin_bundle(bridge, payload, request_id, sources, template['name'])
    if not new:
        return receipt
    try:
        folder = stage / 'files'
        folder.mkdir()
        target = folder / template['name']
        _write_native(target, native_snapshot, selection, template, stage)
        selected_counts, ignored_counts = selection.selected_counts, selection.ignored_counts
        identity, expansion, curves = selection.identity, selection.expansion, selection.curves
        result = {
            'schema': 'mapgis-agent/dxf-import/1',
            'native_sha256': file_sha(target),
            'source_sha256': expected_sha256,
            'crs': template['crs'],
            'dxf_to_native_scale': factor,
            'source_record_mapping': identity,
            'selected_entities': dict(selected_counts),
            'other_kinds_in_selected_layers': dict(ignored_counts),
            'curve_approximation': {
                'tolerance_source_units': p.curve_tolerance,
                'curved_entities': curves,
                'algorithm': 'ezdxf entity.flattening for analytic curves/splines; path.flattening for bulges/HATCH boundaries; its Bezier conversion error is separate from chord tolerance',
            },
            'metadata_restored': bool(witness),
            'restoration_mode': 'EXACT_NATIVE_SNAPSHOT_AFTER_DXF_GEOMETRY_CHECK'
            if native_snapshot
            else 'STANDARD_DXF_TO_NEW_NATIVE',
            'visual_mapping': 'Native bound styles restored when present; otherwise template defaults, text height/width/rotation and explicit native fonts. CAD patterns/blocks/fonts are not guessed.',
        }
        if advanced:
            result.update(
                layout={
                    'name': layout.name,
                    'domain': 'paper_drawing_coordinates' if paper else 'model_WCS',
                    'source_units': p.source_units,
                    'paper_units_confirmed': p.paper_coordinate_units_confirmed,
                    'viewports': 'Explicit selected top-WCS 2D model content composed and clipped in paper units'
                    if p.compose_viewports
                    else 'not composed; a selectedVIEWPORT is explicitlyunsupported',
                },
                block_expansion=dict(expansion),
            )
        if composition:
            result['clipping'] = dict(expansion['clipping'])
        if outlined:
            result['text_outlines'] = {
                'font_bindings': [v.model_dump() for v in p.font_bindings],
                'curve_tolerance_final_drawing_units': p.curve_tolerance,
                'sources': 'Full UTF8 source text and exactfontSHA in source_record_mapping; native CAD_TEXT only when GBK<=240bytes.',
                'layout': 'Single-line TEXT/ATTRIB/constantATTDEF cmap/horizontaladvance, declared alignment/OCS, copied block matrices. No kerning/GSUB/GPOS or richMTEXT layout; no font fallback or originalCADrender equivalence.',
            }
        target.with_name(target.name + '.cad.json').write_text(json_text(result), encoding='utf8')
        return finish_bundle(
            bridge,
            request_id,
            folder,
            {
                'backend': 'ezdxf1.4.5 and existing native writer',
                'metadata_restored': bool(witness),
                'source_preserved': True,
                'restoration_mode': result['restoration_mode'],
                'dxf_to_native_scale': factor,
                'curve_approximation': result['curve_approximation'],
                'selected_entities': dict(selected_counts),
                'other_kinds_in_selected_layers': dict(ignored_counts),
                'source_record_mapping': identity,
                'native_save_reopen': 'separate native operation; no inferred external editor validation',
                **(
                    {'layout': result['layout'], 'block_expansion': result['block_expansion']}
                    if advanced
                    else {}
                ),
                **({'clipping': result['clipping']} if composition else {}),
                **({'text_outlines': result['text_outlines']} if outlined else {}),
            },
        )
    except Exception as exc:
        fail_bundle(bridge, request_id, exc)
        raise
