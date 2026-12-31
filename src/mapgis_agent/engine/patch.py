"""Byte-preserving edits on validated physical records."""
from __future__ import annotations

import io
import math
from pathlib import Path
import struct
from typing import Any

import numpy as np
import shapely
from pymapgis import reader as native

from ..attribute_codec import _convert, read_header
from ..foundation import BridgeError, json_text, sha
from ..io.crs_sidecar import bind_sidecar
from ..io.native import layout_signature, native_ids
from ..snapshot import _parse_native_bytes, read_snapshot


def pack_number(fmt: str, value: Any) -> bytes:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise BridgeError("Numeric values must be finite numbers")
    if fmt in ("B", "h", "H", "i"):
        if int(value) != value:
            raise BridgeError("An integer field cannot store a fractional value")
        value = int(value)
    try:
        return struct.pack("<" + fmt, value)
    except (struct.error, OverflowError) as error:
        raise BridgeError("Value is outside native field storage range") from error


def style_location(kind: str, name: str, blob: bytes, entries: list, rid: int) -> tuple:
    if kind == "LINE":
        mapping = {"color": (native._LINE_COLOR_OFFSET, "h"),
                   "linetype": (native._LINE_LINETYPE_OFFSET, "h"),
                   "width": (native._LINE_WIDTH_OFFSET, "f"),
                   "aux_color": (native._LINE_AUX_COLOR_OFFSET, "h"),
                   "layer": (native._LINE_LAYER_OFFSET, "B")}
        location = (0, 57)
    elif kind == "POINT":
        point_kind = blob[entries[0][0] + rid * 93 + native._POINT_TYPE_OFFSET]
        mapping = {"color": (native._POINT_COLOR_OFFSET, "B"),
                   "angle": (native._POINT_ANGLE_OFFSET, "f"),
                   "layer": (native._POINT_LAYER_OFFSET, "B")}
        if point_kind == 1:
            mapping["symbol_no"] = (native._POINT_SYMBOL_NO_OFFSET, "h")
            mapping["pen_width"] = (49, "f")
        elif point_kind in (2,3):
            mapping={'color':(75,'i'),'layer':(83,'h')}
            if point_kind==2:mapping|={'border_color':(41,'i'),'pen_width':(45,'f'),'filled':(49,'B')}
            else:mapping|={'start_angle':(41,'f'),'end_angle':(45,'f'),'pen_width':(49,'f')}
            if name=='radius_mm':raise BridgeError('POINT_PRIMITIVE: use native operation point.radius with updates/record_id/radius_mm so BAS60 updates the bounds')
        elif point_kind != 0:
            raise BridgeError("Unknown native point kind")
        location = (0, 93)
    else:
        mapping = {"fill_color": (native._POLY_FILL_COLOR_OFFSET, "H"),
                   "pattern": (native._POLY_PATTERN_OFFSET, "H"),
                   "pattern_color": (native._POLY_PATTERN_COLOR_OFFSET, "B"),
                   "layer": (native._POLY_LAYER_OFFSET, "B")}
        location = (8, 40)
    if name not in mapping:
        raise BridgeError(f"Unverified or unsupported {kind} style field: {name}")
    offset, fmt = mapping[name]
    return (*location, offset, fmt)


def _validate_updates(snapshot, record_ids, attributes, style, attribute_updates, style_updates):
    if not record_ids or len(record_ids) != len(set(record_ids)):
        raise BridgeError("Provide a nonempty, unique set of physical record IDs")
    active_row_map = snapshot.id_to_row
    if any(type(i) is not int or i not in active_row_map for i in record_ids):
        raise BridgeError("A requested physical record ID does not exist")
    if not attributes and not style and not attribute_updates and not style_updates:
        raise BridgeError("Provide an attribute or style change")
    if attribute_updates is not None and not isinstance(attribute_updates, dict):
        raise BridgeError('ATTRIBUTE_UPDATES: map canonical string physical IDs to field/value objects')
    field_changes = [(name, value, record_ids) for name, value in attributes.items()]
    selected_keys = {str(rid) for rid in record_ids}
    for key, values in (attribute_updates or {}).items():
        if (not isinstance(key, str) or key not in selected_keys
                or not isinstance(values, dict) or not values):
            raise BridgeError('ATTRIBUTE_UPDATES: only selected physical IDs and nonempty fields allowed')
        if set(values) & set(attributes):
            raise BridgeError('ATTRIBUTE_UPDATE_CONFLICT: uniform and per-record values overlap')
        field_changes.extend((name, value, [int(key)]) for name, value in values.items())
    if style_updates is not None and not isinstance(style_updates,dict):
        raise BridgeError('STYLE_UPDATES: map canonical string physical IDs to graphic field/value objects')
    for key,values in (style_updates or {}).items():
        if not isinstance(key,str) or key not in selected_keys or not isinstance(values,dict) or not values:
            raise BridgeError('STYLE_UPDATES: only selected physical IDs and nonempty fields allowed')
        if set(values)&set(style):raise BridgeError('STYLE_UPDATE_CONFLICT: uniform and per-record graphic values overlap')
    return field_changes


def _patch_fields(before, reader, entries, field_changes, change):
    attr_index = native._ATTR_HEADER_INDEX[reader.shapeType]
    attr_start, attr_size = entries[attr_index]
    stream = io.BytesIO(before)
    count, record_length, fields = read_header(stream, attr_start)
    table_start = attr_start + native._attribute_record_origin(before[attr_start:attr_start + 348], attr_size)[0]
    if count < 1 or record_length <= 0 or table_start + count * record_length > attr_start + attr_size:
        raise BridgeError("Unsupported attribute storage layout")
    field_indices = {f.name: i for i, f in enumerate(fields)}
    if len(field_indices) != len(fields):
        raise BridgeError("Duplicate attribute field names require a native SDK")
    for name, value, targets in field_changes:
        if name not in field_indices:
            raise BridgeError(f"Unknown existing attribute: {name}")
        index = field_indices[name]
        field = fields[index]
        descriptor = attr_start + 348 + index * 39
        storage = struct.unpack_from('<h', before, descriptor + 25)[0]
        # Original external-database keys carry a trailing 2-byte link
        # number. Editing the scalar value must preserve that marker.
        if before[descriptor + 30] & 0x40:
            storage -= 2
        if field.offset < 0 or storage <= 0 or field.offset + storage > record_length:
            raise BridgeError("Invalid attribute field span")
        if field.type_code == 0:
            if not isinstance(value, str) or "\x00" in value:
                raise BridgeError("String attributes require text without NUL")
            try:
                encoded = value.encode("gbk", errors="strict")
            except UnicodeEncodeError as error:
                raise BridgeError("Attribute contains characters unavailable in native GBK") from error
            if len(encoded) >= storage:
                raise BridgeError("Attribute exceeds fixed native field capacity; no truncation performed")
            encoded = encoded.ljust(storage, b"\x00")
        elif field.type_code in (6, 7, 8, 9, 10, 11, 12, 13):
            from pymapgis.writer import _FieldSpec
            width = {6: 4, 7: 10, 8: 1}.get(field.type_code, 256)
            if width > storage:
                raise BridgeError('FIELD_STORAGE: date/time field is too small')
            encoded = _convert(value, _FieldSpec(name, field.type_code, field.offset,
                width, field.length, field.decimals, name))
        else:
            fmt = {1: "B", 2: "h", 3: "i", 4: "f", 5: "d"}.get(field.type_code)
            if fmt is None:
                raise BridgeError('FIELD_TYPE: unsupported existing native attribute type')
            encoded = pack_number(fmt, value)
            if len(encoded) > storage:
                raise BridgeError("Numeric field storage is too small")
        for rid in targets:
            if rid >= count:
                raise BridgeError("Attribute row for this record is missing")
            change(table_start + rid * record_length + field.offset, encoded, rid, "attributes", name)


def _patch_styles(snapshot, record_ids, style, style_updates, change):
    before, reader, entries = snapshot.blob, snapshot.readonly_reader_facade(), snapshot.sections
    active_row_map = snapshot.id_to_row
    for rid in record_ids:
        row_style=style|((style_updates or {}).get(str(rid),{}))
        if reader.shapeType=='POINT' and before[entries[0][0]+rid*93+31] in (2,3) and row_style:
            from ..point_primitives import validate_style
            merged=snapshot.row_style(active_row_map[rid])|row_style
            validate_style(merged,reader.crs)
        for name, value in row_style.items():
            if name != "angle" and isinstance(value, (int, float)) and value < 0:
                raise BridgeError("Style indexes and widths must be nonnegative")
            section, size, offset, fmt = style_location(reader.shapeType, name, before, entries, rid)
            if (rid + 1) * size > entries[section][1]:
                raise BridgeError("Graphic parameter record is missing")
            encoded = pack_number(fmt, value)
            change(entries[section][0] + rid * size + offset, encoded, rid, "style", name)


class PatchEngine:
    def _build_patch(self, path: Path, expected_sha256: str, record_ids: list[int],
                     attributes: dict, style: dict, attribute_updates: dict | None = None,
                     style_updates: dict | None = None) -> tuple[bytes, bytes, list[dict]]:
        return self._patch_snapshot(read_snapshot(path), expected_sha256, record_ids, attributes,
                                    style, attribute_updates, style_updates)

    def _patch_snapshot(self, snapshot, expected_sha256, record_ids, attributes,
                        style, attribute_updates, style_updates):
        path = snapshot.path
        before, reader = snapshot.blob, snapshot.readonly_reader_facade()
        if snapshot.blob_sha256 != expected_sha256:
            raise BridgeError("STALE_SOURCE: read this file again before preparing a change")
        field_changes = _validate_updates(snapshot, record_ids, attributes, style, attribute_updates, style_updates)
        mutable = bytearray(before)
        changes = []

        def change(offset: int, value: bytes, rid: int, group: str, field: str):
            end = offset + len(value)
            if offset < 817 or end > len(mutable):
                raise BridgeError("Patch span is outside a native data record")
            original = before[offset:end]
            if original == value:
                return
            mutable[offset:end] = value
            changes.append({"record_id": rid, "group": group, "field": field,
                            "offset": offset, "before": original.hex(), "after": value.hex()})

        _patch_fields(before, reader, snapshot.sections, field_changes, change)
        _patch_styles(snapshot, record_ids, style, style_updates, change)
        # Check the complete set once. Per-row values can produce large batches;
        # scanning every preceding change while encoding would be quadratic.
        ordered = sorted(changes, key=lambda c: c['offset'])
        if any(a['offset'] + len(bytes.fromhex(a['after'])) > b['offset'] for a,b in zip(ordered, ordered[1:])):
            raise BridgeError("Overlapping patch fields are not supported")
        after = bytes(mutable)
        if len(before) != len(after) or layout_signature(before) != layout_signature(after):
            raise BridgeError("Patch unexpectedly changed the native storage layout")
        _, check, _ = _parse_native_bytes(after, path)
        if tuple(native_ids(check)) != snapshot.ids or len(reader) != len(check):
            raise BridgeError("Physical record identity changed")
        if snapshot.wkb_tuple != tuple(shapely.to_wkb(check.geom)):
            raise BridgeError("Geometry changed during an attribute/style edit")
        return before, after, changes

    def prepare(self, file: str, expected_sha256: str, record_ids: list[int],
                request_id: str, attributes: dict | None = None, style: dict | None = None,
                attribute_updates: dict | None = None, style_updates: dict | None = None) -> dict:
        path = self.owned_path(file)
        request_id = self.request_id(request_id)
        payload = {"kind": "PATCH", "file": str(path), "source_sha256": expected_sha256,
                   "record_ids": record_ids, "attributes": attributes or {}, "style": style or {}}
        if attribute_updates is not None:
            payload['attribute_updates'] = attribute_updates
        if style_updates is not None:
            payload['style_updates'] = style_updates
        payload_hash = sha(json_text(payload).encode())

        with self.connect() as db:
            if (prior := self._existing(db, request_id, payload_hash)) is not None:
                return prior
        snapshot = read_snapshot(path)
        before, after, changes = self._patch_snapshot(
            snapshot, expected_sha256, record_ids, attributes or {}, style or {}, attribute_updates, style_updates)
        changed = int(np.count_nonzero(np.frombuffer(before, dtype=np.uint8) != np.frombuffer(after, dtype=np.uint8)))
        receipt = {"id": request_id, "kind": "PATCH", "source": str(path),
                   "source_sha256": expected_sha256, "candidate_sha256": sha(after),
                   "output": str(self.root / "deliverables" / "patches" / request_id / path.name),
                   "changes": changes, "changed_bytes": changed,
                   "geometry_unchanged": True, "untargeted_bytes_unchanged": True,
                   "desktop_selection": "NOT_USED", "native_reopen": "NOT_VERIFIED"}
        bind_sidecar(receipt, snapshot.sidecar_bytes)
        return self._save_prepared(payload_hash, receipt, before, after)
