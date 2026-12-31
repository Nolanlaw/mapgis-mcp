"""Physical native layout, independent of request persistence and caching."""
from __future__ import annotations

import io
import struct

from pymapgis import Reader, reader as native

from ..foundation import BridgeError, sha
from .crs_sidecar import explicit_crs, validate_declared_crs_compatibility


def _section_entries(raw: bytes) -> list[tuple[int, int]]:
    """Validate the physical table only. Section replacements can move later offsets."""
    if len(raw) < 817 or raw[:8] not in (b"WMAP`D21", b"WMAP`D22", b"WMAP`D23"):
        raise BridgeError("Unsupported or truncated MapGIS 6.x vector file")
    start = struct.unpack_from("<i", raw, 12)[0]
    if start < 16 or start + 160 > len(raw):
        raise BridgeError("Invalid native section table")
    entries = [struct.unpack_from("<2i", raw, start + i * 10) for i in range(16)]
    if any(offset < 0 or size < 0 or offset + size > len(raw) for offset, size in entries):
        raise BridgeError("Native section is outside the file")
    return entries


def _filter_deleted_rows(blob: bytes, reader: Reader, sections: list[tuple[int, int]]) -> None:
    """Keep native physical slot identity when native deletion leaves tombstones.

    The pinned upstream reader only filters polygons through topology. Point and
    line records still include inactive slots, so filtering must precede every
    inspection, patch or snapshot. Attribute ID values do not identify slots.
    """
    stream = io.BytesIO(blob)
    attr_start, attr_size = sections[native._ATTR_HEADER_INDEX[reader.shapeType]]
    count, length, _ = native._read_attribute_header(stream, attr_start)
    table_start = attr_start + native._attribute_record_origin(blob[attr_start:attr_start + 348], attr_size)[0]
    if length < 1 or table_start + count * length > attr_start + attr_size:
        raise BridgeError("Invalid native active-record table")
    physical = list(reader._polygon_active_ids) if reader.shapeType == "POLYGON" else list(range(1, len(reader.geom) + 1))
    geometry_flags = None
    native_count_matches = False
    if reader.shapeType != "POLYGON":
        size = 93 if reader.shapeType == "POINT" else 57
        geometry_flags = [blob[sections[0][0] + rid * size] for rid in physical]
        native_count_matches = (all(flag in (0, 1) for flag in geometry_flags)
                                and sum(geometry_flags) == struct.unpack_from("<I", blob, 260)[0])
    keep = []
    for row, record_id in enumerate(physical):
        if record_id >= count:
            raise BridgeError("Native physical record has no attribute slot")
        flag = blob[table_start + record_id * length]
        if flag not in (0, 1):
            raise BridgeError("Unknown native attribute active flag")
        if reader.shapeType != "POLYGON":
            geometry_flag = geometry_flags[row]
            if geometry_flag != flag:
                # BAS60 may retain the attribute payload of a deleted physical
                # slot. Native GetPnt returns -1 and the active-count header
                # excludes it. An active geometry with missing attributes, an
                # unknown flag or a contradictory count is still rejected.
                if not (geometry_flag == 0 and flag == 1 and native_count_matches):
                    raise BridgeError("INCONSISTENT_ACTIVE_FLAGS: geometry and attributes disagree")
            flag = geometry_flag
        if flag:
            keep.append(row)
    reader._bridge_physical_ids = [physical[row] for row in keep]
    if len(keep) != len(physical):
        reader.geom = [reader.geom[row] for row in keep]
        reader.data = reader.data.iloc[keep]
        for field in ("point_params", "line_params", "polygon_params"):
            frame = getattr(reader, field)
            if len(frame):
                setattr(reader, field, frame.iloc[keep])
        if reader.shapeType == "POLYGON":
            reader._polygon_active_ids = reader._bridge_physical_ids
        reader._build_geodataframe()


def native_ids(reader: Reader) -> list[int]:
    if hasattr(reader, "_bridge_physical_ids"):
        return list(reader._bridge_physical_ids)
    if reader.shapeType == "POLYGON":
        return list(reader._polygon_active_ids)
    return list(range(1, len(reader) + 1))


def require_native_crs(reader: Reader, specification: dict, error_code: str):
    """Derived geometry keeps its source frame unless an explicit transform runs."""
    target = explicit_crs(specification)
    actual = getattr(reader, "effective_crs", reader.crs)
    if not actual and target is None:
        return None
    try:
        validate_declared_crs_compatibility(actual, target, getattr(reader, "bbox", None))
    except BridgeError as exc:
        raise BridgeError(f"{exc} ({error_code})") from exc
    return target


def annotation_text(blob: bytes, entries: list, record_id: int) -> str | None:
    position=entries[0][0]+record_id*93
    if blob[position+31]!=0:
        return None
    length,offset=struct.unpack_from("<Hi",blob,position+1)
    pool,size=entries[1]
    if offset<0 or offset+length>size:
        raise BridgeError("ANNOTATION_POOL_OUT_OF_BOUNDS")
    try:
        return blob[pool+offset:pool+offset+length].decode("gbk",errors="strict")
    except UnicodeDecodeError as exc:
        raise BridgeError("INVALID_GBK_ANNOTATION") from exc


def stale_attribute_headers(blob: bytes) -> list[str]:
    """Warn about signed attribute tables whose header offset MapGIS would misread."""
    kind = {b"WMAP`D23": "POLYGON", b"WMAP`D22": "POINT", b"WMAP`D21": "LINE"}[blob[:8]]
    entries = native._read_header_entries(io.BytesIO(blob), struct.unpack_from("<i", blob, 12)[0], 16)
    warnings = []
    for index in (native._ATTR_HEADER_INDEX[kind], *((2, 5) if kind == "POLYGON" else ())):
        start, size = entries[index]
        head = blob[start:start + 348]
        if size >= 348 and head[:2] == head[320:322] == b"\x60\x44":
            origin, stale = native._attribute_record_origin(head, size)
            if stale:
                warnings.append(f"ATTRIBUTE_HEADER_STALE: 属性表头偏移过期，原生属性管理会错位 (section {index}: header "
                                f"offset {struct.unpack_from('<i', head, 12)[0]}, records at {origin}); "
                                "repair with prepare_attribute_schema keeping every field")
    return warnings


def layout_signature(blob: bytes) -> str:
    """Record locations and attribute descriptors for the byte-offset fast path."""
    start = struct.unpack_from("<i", blob, 12)[0]
    entries = native._read_header_entries(io.BytesIO(blob), start, 16)
    attr_index = native._ATTR_HEADER_INDEX[{b"WMAP`D23": "POLYGON", b"WMAP`D22": "POINT", b"WMAP`D21": "LINE"}[blob[:8]]]
    attr_start, attr_size = entries[attr_index]
    if attr_start + 348 > len(blob):
        raise BridgeError("Attribute table is missing")
    fields = struct.unpack_from("<h", blob, attr_start + 322)[0]
    if fields < 0 or 348 + fields * 39 > attr_size:
        raise BridgeError("Attribute descriptors are outside their section")
    fixed = blob[:16] + blob[start:start + 160]
    fixed += blob[attr_start + 322:attr_start + 348 + fields * 39]
    return sha(struct.pack("<Q", len(blob)) + fixed)
