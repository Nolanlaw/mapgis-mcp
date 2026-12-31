"""Preserve complete native rows, refresh geometry metrics and publish atomically."""
from itertools import groupby
import json
from pathlib import Path
import struct
from tempfile import TemporaryDirectory

import geopandas as gpd
import numpy as np
from pymapgis import reader as native
import shapely

from ..audit.metrics import AREA_FIELDS, LENGTH_FIELDS
from ..creation import PARAMS, _encode_native, _feature_values, _replace_sections, _verify_creation
from ..foundation import BridgeError, json_text, safe_scalar, sha
from ..io.crs_sidecar import make_crs_sidecar, sidecar_path
from ..io.native import _section_entries, annotation_text
from ..point_primitives import style_fields
from ..snapshot import read_candidate
from ..topology import _attribute_table, validate_wp_topology
from .layers import _KINDS, _require_fresh
from .wp import encode_wp


def _selected_styles(selected, shape_type):
    """Gather parameter columns by dense position, including repeated clipped rows."""
    for _, group in groupby(selected, key=lambda item: id(item[1])):
        batch = list(group)
        layer = batch[0][1]
        frame = getattr(layer.reader, shape_type.lower()+'_params')
        if frame is None or frame.empty:
            for _ in batch:
                yield {}
            continue
        rows = [item[2] for item in batch]
        # The common NumPy dtype preserves the old pandas row coercions. A WT
        # annotation, symbol, circle and arc each use different graphic fields.
        columns = dict(zip(frame.columns, frame.take(rows).to_numpy().T.tolist(), strict=True))
        fields = PARAMS[shape_type]
        point_fields = {}
        for i, row in enumerate(rows):
            point_type = columns['point_type'][i] if shape_type == 'POINT' else None
            if point_type is not None:
                if point_type not in point_fields:
                    point_fields[point_type] = PARAMS[shape_type] & style_fields(frame.iloc[row])
                fields = point_fields[point_type]
            style = {key: value for key, values in columns.items()
                     if key in fields and (value := safe_scalar(values[i])) is not None}
            if point_type in (2, 3):
                for key in ('point_type', 'color', 'layer', 'border_color', 'filled'):
                    if key in style:
                        style[key] = int(style[key])
            yield style


def _auxiliary_metadata(first, raw, entries):
    """Keep the source FILETIME in the writer's metadata-only WL/WP sections.

    The encoder otherwise inserts the wall clock on each call, changing both
    the vector hash and the CRS sidecar for identical clips. Only recognize the
    pinned metadata layout. An attribute table is never a source of timestamp bytes.
    """
    replacements = {}
    for index, size, length, paths in ((5, 392, 387, 1), (2, 645, 426, 0)):
        offset, count = entries[index]
        signature = struct.pack('<III', 0, length, paths)
        if count != size or raw[offset+8:offset+20] != signature:
            continue
        source, source_size = first.sections[index]
        stamp = bytes(8)  # No corresponding source timestamp.
        if source_size == size and first.blob[source+8:source+20] == signature:
            stamp = first.blob[source:source+8]
        replacements[index] = stamp + raw[offset+8:offset+size]
    return replacements


_NUMERIC = {1: 'u1', 2: '<i2', 3: '<i4', 4: '<f4', 5: '<f8'}


def _attribute_section(first, selected, geoms, shape_type):
    start = first.sections[native._ATTR_HEADER_INDEX[shape_type]][0]
    origin, width = first.table['data'], first.table['width']
    raw = bytearray(first.blob[start:origin+width])  # header, descriptors and dummy record
    struct.pack_into('<i', raw, 12, origin-start)
    struct.pack_into('<i', raw, 324, len(selected)+1)
    raw.extend(b''.join(layer.row(row) for _, layer, row, _ in selected))
    if shape_type == 'POINT':
        return raw
    measures = {'length': shapely.length(geoms)}
    if shape_type == 'POLYGON':
        measures['area'] = shapely.area(geoms)
    for field in first.table['fields']:
        name = field.name.upper()
        metric = 'length' if name in LENGTH_FIELDS else 'area' if name in AREA_FIELDS else None
        if metric not in measures or field.type_code not in _NUMERIC:
            continue
        values = measures[metric]
        column = np.ndarray((len(values),), _NUMERIC[field.type_code], buffer=raw,
                            offset=origin-start+width+field.offset, strides=(width,))
        if column.dtype.kind in 'iu':
            # Integral descriptors cannot represent fractional measures.
            values = np.rint(values)
            limit = np.iinfo(column.dtype).max
        else:
            limit = np.finfo(column.dtype).max
        if not np.isfinite(values).all() or (values > limit).any():
            raise BridgeError(f'DBS_ATTRIBUTE_RANGE: {field.name} exceeds native precision')
        column[:] = values
    return raw


def _encode_linear(target, selected, geoms, kind, crs, scale):
    styles = list(_selected_styles(selected, kind))
    texts, encoded = [], []
    for (_, layer, row, _), style in zip(selected, styles, strict=True):
        text = annotation_text(layer.blob, layer.sections, layer.ids[row]) if kind == 'POINT' else None
        _, _, _, params = _feature_values({'style': style, 'text': text}, kind, {}, crs)
        encoded.append(params)
        texts.append(text)
    frame = gpd.GeoDataFrame(encoded, geometry=geoms, crs=crs)
    _encode_native(target, frame, scale, kind, geoms, crs, crs is None, texts, styles)
    mapping = [{'feature_id': i} for i in range(1, len(selected)+1)]
    return _verify_creation(target, crs, kind, geoms, mapping, texts, styles, [{}] * len(selected))


def _write_layer(target, kind, selected, scale):
    first = selected[0][1]
    shape_type = _KINDS[kind]
    geoms = np.asarray([part for _, _, _, part in selected], dtype=object)
    crs = None if first.sidecar else first.crs
    if crs is not None:
        scale = struct.unpack_from('<d', first.blob, 143)[0]
    if not np.isfinite(scale) or scale <= 0:
        raise BridgeError('EXPLICIT_SCALE: positive map_scale denominator required')
    attributes = _attribute_section(first, selected, geoms, shape_type)
    attr = native._ATTR_HEADER_INDEX[shape_type]
    if kind == 'wp':
        raw = encode_wp(selected, geoms, attributes, crs, scale)
    else:
        raw = _encode_linear(target, selected, geoms, shape_type, crs, scale)
    entries = _section_entries(raw)
    replacements = _auxiliary_metadata(first, raw, entries) if kind in ('wl', 'wp') else {}
    if kind != 'wp':
        replacements[attr] = attributes
    raw = _replace_sections(raw, entries, replacements)
    target.write_bytes(raw)
    if first.sidecar:
        sidecar_path(target).write_text(json_text(make_crs_sidecar(target.name, raw, first.crs)), encoding='utf-8')
    data = read_candidate(target)
    blob, reader, sections = data
    restored = _attribute_table(blob, sections, attr)
    offset, length = sections[attr]
    actual = getattr(reader, 'effective_crs', reader.crs)
    if (len(reader.geom) != len(selected) or restored['descriptors'] != first.table['descriptors']
            or blob[offset:offset+length] != attributes or not first.crs.equals(actual, ignore_axis_order=True)):
        raise BridgeError('DBS_READBACK: native CRS, geometry or attribute records differ')
    if kind == 'wp':
        validate_wp_topology(target, native_data=data)
        same = shapely.equals_exact(geoms, reader.geom, tolerance=1e-7, normalize=True)
        for i in np.flatnonzero(~same):
            if geoms[i].hausdorff_distance(reader.geom[i]) > 1e-7:
                raise BridgeError('DBS_READBACK: native polygon geometry differs')
    return [{'sheet_id': sheet, 'source_record_id': layer.ids[row], 'output_record_id': i}
            for i, (sheet, layer, row, _) in enumerate(selected, 1)]


def _publish(output, loaded, payload, render):
    marker = 'dbs-receipt.json'
    signature = sha(json_text(payload).encode('utf-8'))

    def read_existing():
        ledger = output/marker
        if not ledger.is_file() or ledger.is_symlink():
            raise BridgeError('OUTPUT_CONFLICT: output directory is already occupied')
        receipt = json.loads(ledger.read_text(encoding='utf-8'))
        if receipt.get('request_sha256') != signature or any(
                not (p := (output/entry['file']).resolve()).is_relative_to(output)
                or not p.is_file() or sha(p.read_bytes()) != entry['sha256'] for entry in receipt['files']):
            raise BridgeError('OUTPUT_CONFLICT: prior DBS output differs')
        return {**receipt, 'output_dir': str(output), 'reconciled': True}

    _require_fresh(loaded)
    if output.exists():
        return read_existing()
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix='dbs-', dir=output.parent) as temp:
        workspace = Path(temp)
        stages = workspace/'publish'
        stages.mkdir()
        report = render(stages)
        files = [{'file': path.relative_to(stages).as_posix(), 'sha256': sha(path.read_bytes())}
                 for path in sorted(stages.rglob('*')) if path.is_file()]
        receipt = {'request_sha256': signature, 'files': files, **report}
        (stages/marker).write_text(json_text(receipt), encoding='utf-8')
        _require_fresh(loaded)
        try:
            stages.rename(output)
        except OSError:
            if output.exists():
                return read_existing()
            raise
    return {**receipt, 'output_dir': str(output), 'reconciled': False}
