"""DBS input validation and immutable layer bindings."""
from __future__ import annotations

from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from itertools import combinations
import math
import os
from pathlib import Path
import struct

import numpy as np
from pyproj import Transformer
from pymapgis import reader as native
import shapely

from ..audit.frames import false_easting
from ..comparison import _extract_attributes
from ..creation import TYPES
from ..foundation import BridgeError, file_sha256, sha
from ..io import fast_codec
from ..io.crs_sidecar import sidecar_path
from ..map_sheets import map_sheets
from ..snapshot import read_snapshot
from ..topology import _attribute_table


_KINDS = {suffix[1:]: kind for suffix, kind in TYPES.items()}
_EPS = 1e-7  # Below one micrometre in the required projected metre frame.


@dataclass
class Layer:
    path: Path
    blob: bytes
    reader: object
    sections: tuple
    table: dict
    schema: list
    crs: object
    sidecar: dict | None
    sidecar_hash: str | None
    ids: tuple
    digest: str | None = None
    source_rows: list | None = None

    def __post_init__(self):
        if self.digest is None:
            self.digest = sha(self.blob)

    def source_row(self, row):
        return self.source_rows[row] if self.source_rows is not None else row

    def binding(self):
        return {'file': str(self.path), 'expected_sha256': self.digest,
                'sidecar_sha256': self.sidecar_hash}

    def row(self, index):
        start = self.table['data']+self.ids[index]*self.table['width']
        return self.blob[start:start+self.table['width']]

    def attrs(self, index):
        values = _extract_attributes(self.reader, index)
        return {field['name']: values[field['name']] for field in self.schema}


@dataclass
class Sheet:
    code: str
    scale: int
    geographic: list
    bounds: list
    layers: dict

    def binding(self):
        return {'sheet_id': self.code, 'layers': {kind: layer.binding() for kind, layer in self.layers.items()}}


def _binding_path(binding):
    if not isinstance(binding, dict) or not {'file', 'expected_sha256'} <= set(binding) <= {
            'file', 'expected_sha256', 'sidecar_sha256'}:
        raise BridgeError('DBS_SCHEMA: bind a file and SHA-256 for each WT/WL/WP layer')
    return Path(binding['file'])


def _read_layer(kind, binding, *, rows=None):
    path = _binding_path(binding).resolve(strict=True)
    if path.suffix.casefold() != '.'+kind:
        raise BridgeError('DBS_SCHEMA: layer suffix differs from its declared type')
    if rows is None:
        snapshot = read_snapshot(path, expected_sha256=binding['expected_sha256'])
    else:
        snapshot = fast_codec.decode_native_subset(
            path, rows, physical_ids=False, expected_sha256=binding['expected_sha256'])
    blob, reader, sections = snapshot.blob, snapshot.readonly_reader_facade(), snapshot.sections
    side_hash = snapshot.sidecar_sha256
    if 'sidecar_sha256' in binding and side_hash != binding['sidecar_sha256']:
        raise BridgeError('CRS_SIDECAR_STALE')
    document, crs = snapshot.crs_contract, snapshot.effective_crs
    if (not crs or not crs.is_projected or len(crs.axis_info) != 2
            or any(not math.isclose(axis.unit_conversion_factor, 1, rel_tol=1e-12) for axis in crs.axis_info)):
        raise BridgeError('DBS_CRS: a projected metre CRS is required')
    if reader.shapeType != _KINDS[kind]:
        raise BridgeError('DBS_SCHEMA: layer type conflicts with the native signature')
    index = native._ATTR_HEADER_INDEX[reader.shapeType]
    table = _attribute_table(blob, sections, index)
    if table is None:
        raise BridgeError('DBS_SCHEMA: missing native field dictionary')
    schema = []
    for field in table['fields']:
        raw = table['descriptors'][field.name]
        try:
            encoded = field.name.encode('gbk', errors='strict')
        except UnicodeError as exc:
            raise BridgeError('DBS_FIELD_GBK') from exc
        if not 0 < len(encoded) <= 19 or raw[:20].split(b'\0', 1)[0] != encoded:
            raise BridgeError('DBS_FIELD_GBK: field name must fit 19 GBK bytes')
        schema.append({'name': field.name, 'type': field.type_code, 'length': field.length,
                       'decimals': field.decimals, 'offset': field.offset,
                       'storage_bytes': struct.unpack_from('<h', raw, 25)[0]})
    geoms = np.asarray(reader.geom, dtype=object)
    if (shapely.is_empty(geoms).any() or not shapely.is_valid(geoms).all()
            or not np.isfinite(shapely.bounds(geoms)).all()):
        raise BridgeError('INVALID_GEOMETRY: DBS sheets require finite valid 2D features')
    return Layer(path, blob, reader, sections, table, schema, crs, document, side_hash,
                 snapshot.ids, snapshot.blob_sha256, rows)


def _shared_boundary(left, right):
    a, b = left.geographic, right.geographic
    for axis in (0, 1):
        other = 1-axis
        low, high = max(a[other], b[other]), min(a[other+2], b[other+2])
        if high <= low + 1e-11:
            continue
        for west, east in ((a, b), (b, a)):
            if math.isclose(west[axis+2], east[axis], abs_tol=1e-11, rel_tol=0):
                return axis, west[axis+2], low, high
    return None


def _load(sheets, read_layer=_read_layer):
    if not isinstance(sheets, list) or len(sheets) < 2:
        raise BridgeError('DBS_SCHEMA: supply at least two standard sheets')
    loaded = []
    reference = None
    for spec in sheets:
        if (not isinstance(spec, dict) or set(spec) != {'sheet_id', 'layers'}
                or not isinstance(spec['layers'], dict) or set(spec['layers']) != set(_KINDS)):
            raise BridgeError('DBS_SCHEMA: a sheet has sheet_id and layers wt, wl and wp')
        layers = {kind: read_layer(kind, spec['layers'][kind]) for kind in _KINDS}
        reference = reference or layers
        frame = reference['wt']
        for kind, layer in layers.items():
            if false_easting(layer.crs) != false_easting(frame.crs):
                raise BridgeError('DBS_FALSE_EASTING: offset differs across layers or sheets')
            if not layer.crs.equals(frame.crs, ignore_axis_order=True) or bool(layer.sidecar) != bool(frame.sidecar):
                raise BridgeError('DBS_CRS: CRS or native/sidecar representation differs')
            if layer.schema != reference[kind].schema:
                raise BridgeError(f'DBS_SCHEMA: ordered native field dictionary differs for {kind}')
        geographic_crs = frame.crs.geodetic_crs
        decoded = map_sheets('decode', {'codes': [spec['sheet_id']]},
                              {'definition': geographic_crs.to_wkt(), 'axis_order': 'xy'})['sheets'][0]
        crs_transform = Transformer.from_crs(geographic_crs, frame.crs, always_xy=True)
        extent = list(crs_transform.transform_bounds(*decoded['geographic_bounds'], densify_pts=64, errcheck=True))
        loaded.append(Sheet(decoded['code'], decoded['map_scale'], decoded['geographic_bounds'], extent, layers))
    if len({sheet.code for sheet in loaded}) != len(loaded) or len({sheet.scale for sheet in loaded}) != 1:
        raise BridgeError('DBS_ADJACENCY: sheet IDs must be distinct and share one standard scale')
    pairs = [(left, right, boundary) for left, right in combinations(loaded, 2)
             if (boundary := _shared_boundary(left, right)) is not None]
    neighbours = defaultdict(set)
    for left, right, _ in pairs:
        neighbours[left.code].add(right.code)
        neighbours[right.code].add(left.code)
    remaining = {sheet.code for sheet in loaded[1:]}
    todo = [loaded[0].code]
    while todo:
        linked = remaining & neighbours[todo.pop()]
        remaining -= linked
        todo.extend(linked)
    if remaining:
        raise BridgeError('DBS_ADJACENCY: the standard neatlines must form a connected set of shared edges')
    return loaded, pairs


def _describe(loaded, pairs):
    frame = loaded[0].layers['wt']
    return {'status': 'VALID', 'scale': loaded[0].scale, 'axis_order': 'xy',
            'crs': {'wkt': frame.crs.to_wkt(), 'epsg': frame.crs.to_epsg(),
                    'false_easting_m': false_easting(frame.crs)},
            'schemas': {kind: layer.schema for kind, layer in loaded[0].layers.items()},
            'sheets': [{**sheet.binding(), 'bbox': sheet.bounds, 'geographic_bbox': sheet.geographic,
                        'crs_contracts': {kind: layer.sidecar for kind, layer in sheet.layers.items()},
                        'source_feature_bounds': {kind: _bounds(layer.reader.geom)
                                                  for kind, layer in sheet.layers.items()}} for sheet in loaded],
            'adjacency': [{'sheets': [left.code, right.code], 'axis': 'xy'[axis],
                           'geographic_ordinate': ordinate, 'geographic_range': [low, high]}
                          for left, right, (axis, ordinate, low, high) in pairs]}


def _bounds(geometries):
    return shapely.total_bounds(geometries).tolist() if len(geometries) else None


def validate_multisheet_schema(sheets):
    """Return ordered native field dictionaries, CRS evidence and standard adjacency."""
    return _describe(*_load(sheets))


def _tolerance(value):
    if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
        raise BridgeError('DBS_TOLERANCE: finite nonnegative metres required')
    return value


def _owned(root, path):
    target = Path(path)
    target = (root/target).resolve() if not target.is_absolute() else target.resolve()
    if not any(target != root/folder and target.is_relative_to(root/folder) for folder in ('work', 'deliverables')):
        raise BridgeError('Writes require a project-owned destination')
    return target


def _require_fresh(loaded):
    """Check every binding, including sheets for which we never open a reader."""
    if len(loaded) >= 4:
        with ThreadPoolExecutor(max_workers=min(len(loaded), 6)) as pool:
            list(pool.map(_check_sheet, loaded))
    else:
        for sheet in loaded:
            _check_sheet(sheet)


def _check_sheet(sheet):
    bindings = sheet.binding()['layers'] if isinstance(sheet, Sheet) else sheet['layers']
    if not isinstance(bindings, dict) or set(bindings) != set(_KINDS):
        raise BridgeError('DBS_SCHEMA: a sheet has sheet_id and layers wt, wl and wp')
    for binding in bindings.values():
        path = _binding_path(binding)
        try:
            if file_sha256(path) != binding['expected_sha256']:
                raise BridgeError('STALE_SOURCE')
        except OSError as exc:
            raise BridgeError('STALE_SOURCE') from exc
        side = sidecar_path(path)
        expected = binding.get('sidecar_sha256')
        try:
            if expected is None:
                stale = os.path.lexists(side)
            else:
                stale = side.is_symlink() or not side.is_file() or file_sha256(side) != expected
        except OSError as exc:
            raise BridgeError('CRS_SIDECAR_STALE') from exc
        if stale:
            raise BridgeError('CRS_SIDECAR_STALE')
