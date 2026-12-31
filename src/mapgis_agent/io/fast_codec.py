"""Read immutable native spans, materializing only selected features and styles."""
from __future__ import annotations

from collections.abc import Mapping
import io
import os
from pathlib import Path
import struct

import numpy as np
import pandas as pd
import shapely
from pymapgis import reader as native

from ..attribute_codec import Reader as AttributeReader, decode, decode_text, read_header
from ..foundation import BridgeError, file_identity, sha
from .crs_sidecar import _sidecar_snapshot, read_crs_sidecar, sidecar_path
from .native import _section_entries
from .snapshot_data import ImmutableNativeSnapshot, _snapshot

_POINT = np.dtype(dict(names=['active', 'x', 'y', 'kind'], formats=['u1', '<f8', '<f8', 'u1'],
                       offsets=[0, 7, 15, 31], itemsize=93))
_FORMATS = {1: 'u1', 2: '<i2', 3: '<i4', 4: '<f4', 5: '<f8'}
_DEFAULT_INIT = AttributeReader.__init__


class _SpanReader:
    """Give upstream vectorized style decoders a read-only section view."""
    def __init__(self, blob):
        self.buf = memoryview(blob)

    def seek(self, pos):
        self.pos = pos

    def read(self, size):
        pos = self.pos
        self.pos += size
        return self.buf[pos:self.pos]


class _Sections(Mapping):
    """Defer passthrough byte copies until a caller actually requests a section."""
    def __init__(self, blob, entries):
        self.blob = blob
        self.entries = {i: (start, size) for i, (start, size) in enumerate(entries) if size}

    def __len__(self):
        return len(self.entries)

    def __iter__(self):
        return iter(self.entries)

    def __getitem__(self, key):
        start, size = self.entries[key]
        return self.blob[start:start + size]

    def __deepcopy__(self, memo):
        # Both descriptors and the backing bytes are immutable.
        return _Sections(self.blob, [self.entries.get(i, (0, 0)) for i in range(16)])


def _layout(blob, sections, kind):
    start, size = sections[native._ATTR_HEADER_INDEX[kind]]
    count, width, fields = read_header(io.BytesIO(blob), start)
    origin = start + native._attribute_record_origin(blob[start:start + 348], size)[0]
    if origin + count * width > start + size:
        raise BridgeError("ATTRIBUTE_RECORDS_TRUNCATED")
    return start, origin, count, width, fields


def _attribute_view(blob, origin, count, width, fields):
    names = [f.name for f in fields]
    formats = [_FORMATS.get(f.type_code, f'S{f.storage}') for f in fields]
    dtype = np.dtype(dict(names=names, formats=formats, offsets=[f.offset for f in fields], itemsize=width))
    return np.frombuffer(memoryview(blob).toreadonly(), dtype=dtype, offset=origin + width, count=count-1)


def _point_view(blob, start, size):
    return np.frombuffer(memoryview(blob).toreadonly(), dtype=_POINT, count=size//93 - 1, offset=start+93)


def views(blob):
    """Physical WT rows excluding the dummy, including inactive slots. Both alias blob."""
    sections = _section_entries(blob)
    if blob[:8] != b"WMAP`D22":
        raise BridgeError("WT_REQUIRED")
    _, origin, count, width, fields = _layout(blob, sections, 'POINT')
    if sections[0][1] != count*93:
        raise BridgeError("Invalid native active-record table")
    return _point_view(blob, *sections[0]), _attribute_view(blob, origin, count, width, fields)


def _metadata(reader, blob, sections, kind, layout, *, partial=False):
    start, _, _, width, fields = layout
    reader.shapeType = kind
    reader.fields = [(f.name, f.type_name, f.length) for f in fields]
    reader._field_meta = {
        'record_length': width,
        'fields': [dict(name=f.name, type_code=f.type_code, offset=f.offset,
                        length=f.length, decimals=f.decimals) for f in fields],
        'raw_descriptors': {f.name: blob[start + 348 + i*39:start + 387 + i*39]
                            for i, f in enumerate(fields)}}
    # A subset must never pass the full layer's sections through the writer.
    reader._raw_sections = {} if partial else _Sections(blob, sections)
    end = max(s + n for s, n in sections if n)
    reader._raw_tail = b'' if partial else blob[end:]
    reader.crs, scale = native._read_crs(io.BytesIO(blob))
    return scale


def _active_slots(blob, sections, kind, layout):
    _, origin, count, width, _ = layout
    flags = np.ndarray((count - 1,), 'u1', buffer=blob, offset=origin+width, strides=(width,))
    if kind == 'POLYGON':
        start, size = sections[3]
        if size < 24 or size % 24 or size//24 != sections[0][1]//57:
            raise BridgeError("TOPOLOGY: inconsistent native record tables")
        topology = np.ndarray((size//24-1, 4), '<i4', buffer=blob, offset=start+24, strides=(24, 4))
        ids = np.unique(topology[:, 2:])
        ids = ids[ids != 0].astype(np.intp)
        if len(ids) and (ids[0] < 1 or ids[-1] >= count):
            raise BridgeError("Native physical record has no attribute slot")
        if (flags[ids-1] > 1).any():
            raise BridgeError("Unknown native attribute active flag")
        return ids[flags[ids-1] == 1] - 1, topology
    size = 93 if kind == 'POINT' else 57
    start, length = sections[0]
    if length != size * count:
        raise BridgeError("Invalid native active-record table")
    active = np.ndarray((count - 1,), 'u1', buffer=blob, offset=start+size, strides=(size,))
    if (flags > 1).any():
        raise BridgeError("Unknown native attribute active flag")
    if not np.array_equal(active, flags):
        if ((active > flags).any() or active.sum() != struct.unpack_from('<I', blob, 260)[0]):
            raise BridgeError("INCONSISTENT_ACTIVE_FLAGS: geometry and attributes disagree")
    return (None if active.all() else np.flatnonzero(active)), None


def _attributes(blob, layout, slots, policy):
    _, origin, count, width, fields = layout
    records = _attribute_view(blob, origin, count, width, fields)
    columns = {}
    ids = range(1, count) if slots is None else (slots + 1).tolist()
    for f in fields:
        if f.type_code in _FORMATS:
            values = records[f.name]
            if slots is not None:
                values = values[slots]
            columns[f.name] = values.astype(np.int64 if f.type_code < 4 else np.float64, copy=False)
        elif f.type_code == 0:
            values = records[f.name]
            if slots is not None:
                values = values[slots]
            columns[f.name] = [decode_text(raw, rid, f.name, origin + rid*width + f.offset, policy)
                               for raw, rid in zip(values, ids)]
            if not len(values):
                columns[f.name] = pd.array([], dtype=pd.Series([""]).dtype)
        else:
            columns[f.name] = np.array([decode(blob[origin+rid*width:origin+(rid+1)*width], f,
                                                record_id=rid, origin=origin+rid*width)
                                        for rid in ids], dtype=object)
    return pd.DataFrame(columns, index=slots if slots is not None else pd.RangeIndex(count-1), copy=False)


def _points(reader, points, scale):
    x, y = points['x'], points['y']
    if scale != 1:
        x, y = x * scale, y * scale
    reader.geom = shapely.points(x, y).tolist()
    reader.bbox = (np.array([np.fmin.reduce(x), np.fmin.reduce(y), np.fmax.reduce(x), np.fmax.reduce(y)])
                   if len(x) else np.zeros(4))


def _try_symbols(reader, blob):
    if blob[:8] != b"WMAP`D22":
        return False
    sections = _section_entries(blob)
    layout = _layout(blob, sections, 'POINT')
    start, origin, count, _, fields = layout
    if (origin != start + 348 + 39 * len(fields) or
            any(blob[start + 348 + 39*i + 30] & 0x40 for i in range(len(fields)))):
        return False
    if (sections[0][1] != 93 * count or count <= 1 or any(f.type_code >= 6 for f in fields)
            or len({f.name for f in fields}) != len(fields)):
        return False
    points = _point_view(blob, *sections[0])
    slots, _ = _active_slots(blob, sections, 'POINT', layout)
    if slots is not None:
        points = points[slots]
    if not (points['kind'] == 1).all():
        return False
    scale = _metadata(reader, blob, sections, 'POINT', layout)
    reader.data = _attributes(blob, layout, slots, reader.encoding_policy)
    params = native._read_point_params(_SpanReader(blob), *sections[0])
    reader.point_params = params if slots is None else params.iloc[slots]
    reader._bridge_physical_ids = range(1, count) if slots is None else (slots + 1).tolist()
    _points(reader, points, scale)
    return True


class _DeferredReader(AttributeReader):
    """Keep the pinned parser and its attribute extensions, defer the spatial join."""

    def _parse(self, stream):
        # AttributeReader initializes an empty frame and writes its attrs during
        # parsing. Drop that placeholder once the field metadata is complete.
        if (not isinstance(stream, io.BytesIO) or AttributeReader.__init__ is not _DEFAULT_INIT
                or not _try_symbols(self, stream.getvalue())):
            super()._parse(stream)
        del self.geodataframe

    def _build_geodataframe(self):
        # Called during parsing and after filtering tombstones. The upstream
        # bounds reduction skips NaNs independently in each coordinate.
        if not self.geom:
            self.bbox = np.zeros(4)
            return
        bounds = shapely.bounds(self.geom)
        self.bbox = np.r_[np.fmin.reduce(bounds[:, :2]), np.fmax.reduce(bounds[:, 2:])]

    def __getattr__(self, name):
        if name == 'geodataframe':
            super()._build_geodataframe()
            return self.geodataframe
        raise AttributeError(name)


def _line(blob, sections, slot, scale):
    count, offset = struct.unpack_from('<2i', blob, sections[0][0] + (int(slot)+1)*57 + 10)
    start, length = sections[1]
    if count < 0 or offset < 0 or offset + 16*count > length:
        raise BridgeError("Native arc coordinates outside the file")
    points = np.frombuffer(blob, dtype='<f8', offset=start+offset, count=2*count).reshape(-1, 2)
    return shapely.LineString(points if scale == 1 else points * scale)


def _subset_geometry(reader, blob, sections, slots, topology, scale):
    kind = reader.shapeType
    if kind == 'POINT':
        _points(reader, _point_view(blob, *sections[0])[slots], scale)
        return
    if kind == 'LINE':
        reader.geom = [_line(blob, sections, slot, scale) for slot in slots]
    else:
        # Preserve the original arc order and both owners for shared edges.
        touched = np.isin(topology[:, 2:], slots+1).any(axis=1)
        arcs = [_line(blob, sections, i, scale) for i in np.flatnonzero(touched)]
        builder = native._PolygonTopologyBuilder(arcs, topology[touched])
        reader.geom = [builder.build(pid) for pid in reader._polygon_active_ids]
    reader._build_geodataframe()


def _subset_style(reader, blob, sections, slots):
    section, width, decoder, name = {
        'POINT': (0, 93, native._read_point_params, 'point_params'),
        'LINE': (0, 57, native._read_line_params, 'line_params'),
        'POLYGON': (8, 40, native._read_polygon_params, 'polygon_params'),
    }[reader.shapeType]
    start, length = sections[section]
    if len(slots) and int(slots.max()+2)*width > length:
        raise BridgeError("Graphic parameter record is missing")
    selected = np.frombuffer(blob, dtype=f'V{width}', count=length//width, offset=start)[slots+1]
    raw = bytes(width) + selected.tobytes()
    frame = decoder(io.BytesIO(raw), 0, len(raw))
    frame.index = slots
    setattr(reader, name, frame)
    if reader.shapeType == 'POINT':
        from ..point_primitives import decode as decode_primitive
        decode_primitive(blob, reader, sections)


def decode_native_subset(path_or_blob, row_indices, *, physical_ids=False, expected_sha256=None,
                         encoding_policy='strict') -> ImmutableNativeSnapshot:
    """Decode zero-based dense RTree rows in caller order, or 1-based physical_ids.

    The resulting snapshot has the same row accessors as read_snapshot. Passing
    a path also binds the CRS companion. Bytes alone only carry native metadata.
    No unselected geometry, style frame or attribute value is constructed.
    """
    if encoding_policy not in ('strict', 'gb18030'):
        raise BridgeError('ATTRIBUTE_ENCODING_POLICY')
    on_disk = isinstance(path_or_blob, (str, os.PathLike))
    if on_disk:
        path = Path(path_or_blob).resolve(strict=True)
        identity = file_identity(path)
        blob = path.read_bytes()
        (_, _, side_digest), raw = _sidecar_snapshot(sidecar_path(path))
    else:
        path = Path('<memory>')
        blob = bytes(path_or_blob)
        raw = side_digest = None
    digest = sha(blob)
    if expected_sha256 is not None and expected_sha256 != digest:
        raise BridgeError('STALE_SOURCE')
    sections = _section_entries(blob)
    kind = native._GEOMETRY_TYPE_MAP[blob[:8]]
    layout = _layout(blob, sections, kind)
    active, topology = _active_slots(blob, sections, kind, layout)
    indices = list(row_indices)
    if any(isinstance(i, (bool, np.bool_)) or not isinstance(i, (int, np.integer))
           or int(i) < int(physical_ids) or int(i) >= layout[2] for i in indices):
        raise BridgeError('RECORD_IDS: invalid row index')
    if len(set(indices)) != len(indices):
        raise BridgeError('RECORD_IDS: duplicate row index')
    selected = np.asarray(indices, dtype=np.intp)
    if physical_ids:
        slots = selected - 1
        if active is not None and not np.isin(slots, active).all():
            raise BridgeError('RECORD_IDS: inactive physical record')
    else:
        if len(selected) and selected.max() >= (layout[2]-1 if active is None else len(active)):
            raise BridgeError('RECORD_IDS: index outside active rows')
        slots = selected if active is None else active[selected]
    reader = _DeferredReader.__new__(_DeferredReader)
    reader._filepath = os.fspath(path)
    reader._make_valid = reader._read_point_params = False
    reader._read_graphic_params = True
    reader.encoding_policy = encoding_policy
    reader._bridge_physical_ids = (slots + 1).tolist()
    reader._polygon_active_ids = reader._bridge_physical_ids if kind == 'POLYGON' else []
    reader.point_params, reader.line_params, reader.polygon_params = (pd.DataFrame() for _ in range(3))
    scale = _metadata(reader, blob, sections, kind, layout, partial=True)
    reader.data = _attributes(blob, layout, slots, encoding_policy)
    _subset_geometry(reader, blob, sections, slots, topology, scale)
    _subset_style(reader, blob, sections, slots)
    if raw is not None:
        declared = read_crs_sidecar(path, file_bytes=blob)
        if declared is None:
            raise BridgeError('CRS_SIDECAR_STALE')
        reader.mapgis_crs_contract, reader.effective_crs = declared
        reader._bridge_sidecar_bytes = raw
    if on_disk and (file_identity(path) != identity or _sidecar_snapshot(sidecar_path(path))[1] != raw):
        raise BridgeError('STALE_DURING_READ')
    return _snapshot(path, blob, reader, sections, raw, digest, side_digest)
