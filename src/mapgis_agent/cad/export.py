"""Stage native layers, bind each DXF handle and verify the saved drawing."""

import shutil
from collections import Counter
from pathlib import Path

import ezdxf
from pyproj import CRS
from shapely.affinity import scale
from shapely.geometry import shape

from ..artifacts import begin_bundle, fail_bundle, finish_bundle
from ..exchange_io.companions import companion_guard
from ..features import _native_collection
from ..foundation import BridgeError, file_sha, json_text
from ..snapshot import read_snapshot
from .geometry import _geometry, _geometry_same
from .models import UNITS, DxfExportParameters, DxfSource
from .source import _document
from .units import _factor, _unit, check_text_style, map_scale, text_height, text_units


def _layers(root, files, p, factor):
    sources, collections, used = [], [], set()
    for value in files:
        v = DxfSource.model_validate(value)
        collection, info = _native_collection(v.file, v.expected_sha256, None)
        layer = v.layer or Path(v.file).stem
        if not ezdxf.lldxf.validator.is_valid_layer_name(layer) or layer.casefold() in used:
            raise BridgeError('DXF_LAYER_NAME: provide unique valid CAD layer names')
        used.add(layer.casefold())
        if info['crs_wkt'] and (
            p.crs.get('kind') == 'local' or not CRS(info['crs_wkt']).equals(CRS(p.crs['definition']))
        ):
            raise BridgeError('DXF_COORDINATE_FRAME: native CRS and explicit source context differ')
        snapshot = read_snapshot(v.file, expected_sha256=v.expected_sha256)
        if snapshot.crs_contract != info.get("crs_sidecar"):
            raise BridgeError("CRS_SIDECAR_STALE")
        sources.append({"file": str(snapshot.path), "sha256": snapshot.blob_sha256})
        sources.append(companion_guard(snapshot))
        units = text_units(snapshot.effective_crs or None, map_scale(root, snapshot), p.units, factor)
        collections.append((layer, collection, info, units))
    if sum(len(c["features"]) for _, c, _, _ in collections) > 200000:
        raise BridgeError("DXF_ENTITY_LIMIT")
    return sources, collections


def _attributes(layer, style, colors, losses):
    color = style.get("fill_color", style.get("color"))
    common = {"layer": layer, "color": 7}
    key = str(color)
    if key not in colors and isinstance(color, float) and color.is_integer():
        key = str(int(color))
    if key in colors:
        rgb = colors[key]
        if len(rgb) != 3 or any(not 0 <= v <= 255 for v in rgb):
            raise BridgeError("DXF_RGB")
        common["true_color"] = ezdxf.colors.rgb2int(rgb)
    else:
        losses["native_color_rendered_as_CAD_black_white"] += 1
    return common


def _entities(space, geometry, feature, common, units, losses):
    native_style = feature["style"]
    entities = []
    if geometry.geom_type == 'Point':
        if feature.get('text') is not None:
            h = text_height(native_style, units)
            entities = [
                space.add_text(
                    feature['text'],
                    dxfattribs={
                        **common,
                        'insert': geometry.coords[0],
                        'height': h,
                        'width': float(native_style['width']) / float(native_style['height']),
                        'rotation': float(native_style.get('angle', 0.0)),
                        'style': 'MAPGIS_TEXT',
                    },
                )
            ]
            losses['native_font_and_anchor_approximated_by_left_baseline_TEXT'] += 1
        else:
            entities = [space.add_point(geometry.coords[0], dxfattribs=common)]
            losses['native_symbol_rendered_as_POINT'] += 1
    elif geometry.geom_type in {'LineString', 'MultiLineString'}:
        parts = list(geometry.geoms) if geometry.geom_type == 'MultiLineString' else [geometry]
        for part in parts:
            entities.append(space.add_lwpolyline(list(part.coords), format='xy', dxfattribs=common))
        losses['native_line_pattern_width_not_rendered'] += 1
    else:
        parts = list(geometry.geoms) if geometry.geom_type == 'MultiPolygon' else [geometry]
        entity = space.add_hatch(color=7, dxfattribs=common)
        for part in parts:
            entity.paths.add_polyline_path(list(part.exterior.coords), is_closed=True, flags=1)
            for ring in part.interiors:
                entity.paths.add_polyline_path(list(ring.coords), is_closed=True, flags=0)
        entities = [entity]
        if native_style.get('pattern', 0):
            losses['native_fill_pattern_rendered_as_solid_HATCH'] += 1
    return entities


def _write_layer(doc, layer, collection, info, units, p, factor, records, losses):
    doc.layers.new(layer)
    space = doc.modelspace()
    for feature in collection["features"]:
        geometry = scale(shape(feature["geometry"]), xfact=factor, yfact=factor, origin=(0, 0))
        common = _attributes(layer, feature["style"], p.colors, losses)
        entities = _entities(space, geometry, feature, common, units, losses)
        # Bind a multipart line's actual part up front. Avoid a search through
        # the whole line for every handle during independent readback.
        for i, entity in enumerate(entities):
            part = feature
            if geometry.geom_type == "MultiLineString":
                part = {
                    **feature,
                    "geometry": {"type": "LineString", "coordinates": feature["geometry"]["coordinates"][i]},
                }
            records[entity.dxf.handle] = {
                "source": info,
                "feature": part,
                "layer": layer,
                "entity_type": entity.dxftype(),
            }


def _verify_dxf(output, records, factor):
    expected = dict(records)
    for entity in _document(output).modelspace():
        record = expected.pop(entity.dxf.handle, None)
        if record is None or record["layer"] != entity.dxf.layer or record["entity_type"] != entity.dxftype():
            raise BridgeError("DXF_ENTITY_READBACK_DIFF")
        actual, text, style = _geometry(entity, None)
        feature = record["feature"]
        desired = scale(shape(feature["geometry"]), xfact=factor, yfact=factor, origin=(0, 0))
        if not _geometry_same(desired, actual):
            raise BridgeError("DXF_GEOMETRY_READBACK_DIFF")
        if feature.get("text") != text:
            raise BridgeError("DXF_TEXT_READBACK_DIFF")
        if text is not None:
            check_text_style(style, feature["style"], record["source"])
    if expected:
        raise BridgeError("DXF_ENTITY_READBACK_DIFF")


def prepare_dxf_export(bridge, files, parameters, request_id):
    p = (
        parameters
        if isinstance(parameters, DxfExportParameters)
        else DxfExportParameters.model_validate(parameters)
    )
    if Path(p.name).suffix.lower() != '.dxf':
        raise BridgeError('DXF_OUTPUT_NAME')
    if not 1 <= len(files) <= 100:
        raise BridgeError('DXF_SOURCE_FILES')
    factor = _factor(_unit(p.crs), UNITS[p.units][1])
    sources, collections = _layers(bridge.root, files, p, factor)
    payload = {
        'operation': 'exchange.dxf_export',
        'files': [DxfSource.model_validate(v).model_dump() for v in files],
        'parameters': p.model_dump(),
        'dxf_protocol': 2,
    }
    stage, receipt, new = begin_bundle(bridge, payload, request_id, sources, p.name)
    if not new:
        return receipt
    try:
        folder = stage / 'files'
        folder.mkdir()
        output = folder / p.name
        doc = ezdxf.new('R2013')
        doc.units = UNITS[p.units][0]
        doc.styles.new('MAPGIS_TEXT', dxfattribs={'font': p.font})
        records = {}
        losses = Counter()
        snapshots = []
        for source_index, (layer, collection, info, units) in enumerate(collections, 1):
            snapshot_name = f'source-{source_index:04d}' + Path(info['path']).suffix.lower()
            shutil.copyfile(info['path'], folder / snapshot_name)
            if file_sha(folder / snapshot_name) != info['sha256']:
                raise BridgeError('STALE_SOURCE')
            # Store the complete physical ID vector once per layer. Repeating
            # it in every handle's source would make the sidecar quadratic.
            ids = info.pop("physical_record_ids")
            snapshots.append(
                {
                    "name": snapshot_name,
                    "sha256": info["sha256"],
                    "layer": layer,
                    "physical_record_ids": ids,
                    **units,
                }
            )
            info = {**info, "snapshot_name": snapshot_name, "native_map_scale": units["map_scale"], **units}
            _write_layer(doc, layer, collection, info, units, p, factor, records, losses)
        doc.saveas(output)
        _verify_dxf(output, records, factor)
        sidecar = {
            'schema': 'mapgis-agent/dxf/1',
            'dxf_sha256': file_sha(output),
            'crs': p.crs,
            'units': p.units,
            'native_to_dxf_scale': factor,
            'native_snapshots': snapshots,
            'entities': records,
            'visual_losses': dict(losses),
            'metadata_scope': 'original native attributes/styles/text per handle; only restored for the exact complete DXF and matching coordinate context',
        }
        output.with_name(output.name + '.json').write_text(json_text(sidecar), encoding='utf8')
        return finish_bundle(
            bridge,
            request_id,
            folder,
            {
                'backend': 'ezdxf1.4.5',
                'entities': len(records),
                'native_to_dxf_scale': factor,
                'units': p.units,
                'geometry_text_readback': True,
                'visual_losses': dict(losses),
                'source_preserved': True,
                'native_metadata_in_bound_sidecar': True,
            },
        )
    except Exception as exc:
        fail_bundle(bridge, request_id, exc)
        raise
