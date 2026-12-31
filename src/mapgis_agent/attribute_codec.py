"""Exact native extensions to the pinned geometry reader; no global monkeypatch.

Types 8..13 are declared by the installed AttCom Enum_Field_Type. BASROOT's
CalLengthOffset/GetFieldOnNumb establish their 1/256-byte storage. Media values
are references only: reading this module never opens or plays their targets.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import datetime as dt
from decimal import Decimal, InvalidOperation
import io
import math
import os
import struct

import geopandas as gpd
import pandas as pd
from pymapgis import reader as native, writer

from .foundation.exceptions import BridgeError

MEDIA_TYPES = {9: 'multimedia_text', 10: 'multimedia_image', 11: 'multimedia_map',
               12: 'multimedia_audio', 13: 'multimedia_video'}


def invalid(message):
    raise BridgeError(message)


@dataclass(frozen=True)
class Field(native._Field):
    storage: int = field(default=0, compare=False)

    @property
    def type_name(self):
        return 'boolean' if self.type_code == 8 else MEDIA_TYPES.get(self.type_code, super().type_name)


def read_header(stream, start):
    """Keep every descriptor in order; reject types whose storage is not decoded."""
    stream.seek(start)
    head = stream.read(348)
    if len(head) != 348:
        invalid('ATTRIBUTE_HEADER_TRUNCATED')
    if head[:2] != b'\x60\x44' or head[320:322] != b'\x60\x44':
        invalid('ATTRIBUTE_HEADER_SIGNATURE')
    field_count, count, width = struct.unpack_from('<hih', head, 322)
    if not 0 <= field_count <= 1000 or count < 1 or width < 1:
        invalid('ATTRIBUTE_HEADER_LAYOUT')
    fields = []
    for _ in range(field_count):
        raw = stream.read(39)
        if len(raw) != 39:
            invalid('ATTRIBUTE_DESCRIPTOR_TRUNCATED')
        code = raw[20]
        if code > 13:
            invalid(f'ATTRIBUTE_TYPE_UNSUPPORTED: {code}; descriptor retained in original file')
        name, code, offset, length, decimals = native._FIELD_DESCRIPTOR_STRUCT.unpack(raw)
        storage = struct.unpack_from('<h', raw, 25)[0]
        if storage < 1 or offset < 1 or offset + storage > width:
            invalid('ATTRIBUTE_FIELD_STORAGE')
        minimum = {1: 1, 2: 2, 3: 4, 4: 4, 5: 8, 6: 4, 7: 10, 8: 1}.get(code, 256 if code in MEDIA_TYPES else 1)
        if storage < minimum:
            invalid('ATTRIBUTE_FIELD_STORAGE')
        if raw[30] & 0x40:  # trailing external database link, outside the value
            storage -= 2
        if storage < minimum:
            invalid('ATTRIBUTE_FIELD_STORAGE')
        label = decode_text(name, 0, '<descriptor>', stream.tell() - 39)
        fields.append(Field(label, code, offset, length, decimals, storage))
    return count, width, fields


def decode_text(raw, record_id, name, offset, encoding_policy='strict'):
    """Decode the entire value before NUL. Never return a valid prefix on error."""
    if encoding_policy not in ('strict', 'gb18030'):
        invalid('ATTRIBUTE_ENCODING_POLICY: expected strict or gb18030')
    value = bytes(raw).partition(b'\0')[0]
    try:
        return value.decode('gbk' if encoding_policy == 'strict' else 'gb18030')
    except UnicodeDecodeError as exc:
        start = max(0, exc.start - 16)
        preview = value[start:exc.start + 32].hex()
        raise BridgeError(f'ATTRIBUTE_ENCODING_ERROR: record={record_id} field={name} '
                          f'offset={offset + exc.start} raw_hex={preview}') from exc


def decode(record, field, *, record_id=0, origin=0, encoding_policy='strict'):
    code, offset = field.type_code, field.offset
    if code == 0:
        size = getattr(field, 'storage', 0) or field.length
        return decode_text(record[offset:offset + size], record_id, field.name,
                           origin + offset, encoding_policy)
    if code == 8:
        value = record[offset]
        if value not in (0, 1):
            invalid(f'ATTRIBUTE_BOOLEAN_INVALID: {field.name}={value}')
        return bool(value)
    if code in MEDIA_TYPES:
        raw = record[offset:offset + 256]
        if len(raw) != 256 or b'\0' not in raw:
            invalid('ATTRIBUTE_MULTIMEDIA_STORAGE')
        try:
            return raw.split(b'\0', 1)[0].decode('gbk', errors='strict')
        except UnicodeError:
            invalid('ATTRIBUTE_MULTIMEDIA_ENCODING')
    if code == 6:
        raw = record[offset:offset + 4]
        if raw == b'\0' * 4:
            return None
        try:
            return dt.date(*struct.unpack('<hBB', raw))
        except (ValueError, struct.error):
            invalid(f'ATTRIBUTE_DATE_INVALID: {field.name}; nonzero invalid date is not NULL')
    if code == 7:
        hour, minute, seconds = struct.unpack_from('<BBd', record, offset)
        if not math.isfinite(seconds) or not 0 <= seconds < 60:
            invalid('ATTRIBUTE_TIME_INVALID')
        micros = round(seconds * 1_000_000)
        if abs(seconds - micros / 1_000_000) > 1e-12:
            invalid('ATTRIBUTE_TIME_SUBMICROSECOND_UNREPRESENTABLE')
        try:
            return dt.time(hour, minute, micros // 1_000_000, micros % 1_000_000)
        except ValueError:
            invalid('ATTRIBUTE_TIME_INVALID')
    return native._decode_attribute_field(record, field)


def _convert(value, spec):
    try:
        if spec.type_code == 8:
            if type(value) not in (bool, int) or value not in (False, True):
                raise ValueError('FIELD_BOOLEAN_REQUIRED: true/false or integer 0/1; no NULL storage')
            return bytes([int(value)])
        if spec.type_code in MEDIA_TYPES:
            from pathlib import PureWindowsPath
            if not isinstance(value, str) or '\x00' in value or len(value.encode('gbk')) > 255:
                raise ValueError('FIELD_MULTIMEDIA_REFERENCE: 0..255 GBK bytes required')
            reference = PureWindowsPath(value)
            if reference.drive or reference.root or '..' in reference.parts or any(':' in p for p in reference.parts):
                raise ValueError('FIELD_MULTIMEDIA_REFERENCE: relative local reference without traversal required')
            if any(PureWindowsPath(p).is_reserved() or p.endswith((' ', '.')) or any(c in p for c in '<>"|?*') for p in reference.parts):
                raise ValueError('FIELD_MULTIMEDIA_REFERENCE: valid Windows file components required')
            return value.encode('gbk').ljust(256, b'\0')
        if spec.type_code == 0:
            value = '' if value is None else str(value)
            if '\x00' in value or len(value.encode('gbk')) >= spec.storage:
                raise ValueError('FIELD_STRING_TRUNCATION')
        elif spec.type_code in (1, 2, 3):
            if isinstance(value, bool) or value is None:
                raise ValueError('FIELD_INTEGER_REQUIRED')
            number = Decimal(str(value))
            limits = {1: (0, 255), 2: (-32768, 32767), 3: (-2147483648, 2147483647)}[spec.type_code]
            if not number.is_finite() or number != number.to_integral_value() or not limits[0] <= number <= limits[1]:
                raise ValueError('FIELD_CONVERSION_LOSS')
            value = int(number)
        elif spec.type_code in (4, 5):
            if isinstance(value, bool) or value is None or not math.isfinite(float(value)):
                raise ValueError('FIELD_FINITE_NUMBER_REQUIRED')
            value = float(value)
            if spec.type_code == 4 and abs(value) > 3.4028234663852886e38:
                raise ValueError('FIELD_CONVERSION_LOSS')
        elif spec.type_code == 6 and isinstance(value, str):
            value = dt.date.fromisoformat(value)
        elif spec.type_code == 7 and isinstance(value, str):
            value = dt.time.fromisoformat(value)
        if spec.type_code == 7 and value is None:
            raise ValueError('FIELD_TIME_NULL_UNREPRESENTABLE: zero bytes mean midnight, not NULL')
        if spec.type_code == 7 and value is not None and value.tzinfo is not None:
            raise ValueError('FIELD_TIMEZONE_UNREPRESENTABLE')
        return writer._pack_attribute_field(value, spec)
    except (ValueError, TypeError, OverflowError, InvalidOperation, UnicodeError, AttributeError, struct.error) as exc:
        raise BridgeError('FIELD_CONVERSION: ' + spec.name + ': ' + str(exc)) from exc


class Reader(native.Reader):
    def __init__(self, filepath, make_valid=True, read_point_params=False, read_graphic_params=False,
                 *, blob: bytes | None = None, encoding_policy='strict'):
        if encoding_policy not in ('strict', 'gb18030'):
            invalid('ATTRIBUTE_ENCODING_POLICY: expected strict or gb18030')
        self.encoding_policy = encoding_policy
        if blob is None:
            super().__init__(filepath, make_valid=make_valid, read_point_params=read_point_params,
                             read_graphic_params=read_graphic_params)
            return

        # Mirror the pinned Reader's pre-parse state without reopening the source.
        self._filepath = os.fspath(filepath)
        self._make_valid = make_valid
        self._read_point_params = read_point_params
        self._read_graphic_params = read_graphic_params
        self.shapeType = None
        self.crs = ""
        self.bbox = None
        self.fields = []
        self.data = pd.DataFrame()
        self.geom = []
        self.point_params = pd.DataFrame()
        self.line_params = pd.DataFrame()
        self.polygon_params = pd.DataFrame()
        self.geodataframe = gpd.GeoDataFrame()
        self._polygon_active_ids = []
        self._parse(io.BytesIO(blob))

    def _parse(self, stream):
        # The pinned reader's geometry and topology implementation is reused.
        # Its temporary attribute view uses a known byte placeholder for types
        # it would silently skip. Original metadata and values replace that
        # view before this Reader can escape; disk bytes never change.
        stream.seek(0)
        blob = stream.read()
        start = struct.unpack_from('<i', blob, 12)[0]
        sections = native._read_header_entries(io.BytesIO(blob), start, 16)
        kind = native._GEOMETRY_TYPE_MAP[blob[:8]]
        attr, size = sections[native._ATTR_HEADER_INDEX[kind]]
        count, width, fields = read_header(io.BytesIO(blob), attr)
        origin = attr + native._attribute_record_origin(blob[attr:attr + 348], size)[0]
        if origin + count * width > attr + size:
            invalid('ATTRIBUTE_RECORDS_TRUNCATED')
        extended = any(f.type_code >= 6 for f in fields)
        if extended:
            view = bytearray(blob)
            for i, field in enumerate(fields):
                if field.type_code >= 6:
                    view[attr + 348 + i * 39 + 20] = 1
            super()._parse(io.BytesIO(view))
            self._raw_sections[native._ATTR_HEADER_INDEX[kind]] = blob[attr:attr + size]
        else:
            super()._parse(io.BytesIO(blob))
        self.fields = [(f.name, f.type_name, f.length) for f in fields]
        self._field_meta['fields'] = [dict(name=f.name, type_code=f.type_code, offset=f.offset,
                                           length=f.length, decimals=f.decimals) for f in fields]
        self._field_meta['raw_descriptors'] = {f.name: blob[attr + 348 + i * 39:attr + 348 + (i + 1) * 39]
                                               for i, f in enumerate(fields)}
        ids = self._polygon_active_ids if kind == 'POLYGON' else range(1, count)
        for f in fields:
            if f.type_code != 0 and f.type_code < 6:
                continue
            values = []
            for rid in ids:
                active = blob[origin + rid * width] == 1
                if kind != 'POLYGON':
                    active = active and blob[sections[0][0] + rid * (93 if kind == 'POINT' else 57)] == 1
                pos = origin + rid * width
                if f.type_code == 0:
                    value = decode_text(blob[pos + f.offset:pos + f.offset + f.storage],
                                        rid, f.name, pos + f.offset, self.encoding_policy) if active else ''
                else:
                    value = decode(blob[pos:pos + width], f) if active else None
                values.append(value)
            self.data[f.name] = pd.Series(values, index=self.data.index, dtype=object if f.type_code else self.data[f.name].dtype)
        if extended or any(f.type_code == 0 for f in fields):
            self._build_geodataframe()
        self.geodataframe.attrs['mapgis_field_meta'] = self._field_meta
