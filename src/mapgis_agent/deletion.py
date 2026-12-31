"""Tombstone native physical slots. Preserve shared WP arcs and leave pools in place."""
from __future__ import annotations

import io
from pathlib import Path
import struct
import tempfile

from pymapgis import reader as native

from .attribute_codec import read_header
from .foundation import BridgeError, json_text, sha
from .io.crs_sidecar import bind_sidecar
from .io.native import native_ids
from .ledger.sqlite_ledger import SQLiteLedger as Bridge
from .snapshot import read_candidate, read_snapshot


def _remove_owners(before, sections, deleted, active, change):
    """Only retire an arc when the last incident region was removed."""
    start, length = sections[0]
    topology, size = sections[3]
    if length % 57 or size != length//57 * 24 or sections[8][1] % 40:
        raise BridgeError("DELETE_LAYOUT: inconsistent WP topology spans")
    live = retired = 0
    for aid in range(1, length//57):
        pos = start + aid*57
        owners = topology + aid*24 + 8
        left, right = struct.unpack_from('<2i', before, owners)
        if before[pos] not in (0, 1) or (left or right) and not before[pos]:
            raise BridgeError("DELETE_LAYOUT: invalid WP arc active flag")
        live += before[pos]
        if not {left, right} - {0} <= active:
            raise BridgeError("DELETE_LAYOUT: dangling WP owner")
        if left not in deleted and right not in deleted:
            continue
        retained = (0 if left in deleted else left, 0 if right in deleted else right)
        change(owners, struct.pack('<2i', *retained), aid, "topology", "owners")
        if retained == (0, 0):
            change(pos, b'\0', aid, "arc", "active")
            retired += 1
    if live != struct.unpack_from('<I', before, 260)[0]:
        raise BridgeError("DELETE_LAYOUT: native active count disagrees with WP arc flags")
    change(260, struct.pack('<I', live-retired), None, "header", "arc_count")


def _tombstones(before, sections, kind, active, record_ids):
    wp = kind == "POLYGON"
    header = 276 if wp else 260
    if struct.unpack_from("<I", before, header)[0] != len(active):
        raise BridgeError("DELETE_LAYOUT: native active count disagrees with record flags")
    if (not record_ids or any(type(i) is not int for i in record_ids)
            or len(record_ids) != len(set(record_ids)) or not set(record_ids).issubset(active)):
        raise BridgeError("DELETE_IDS: provide unique active physical record IDs")
    attr_start, attr_size = sections[native._ATTR_HEADER_INDEX[kind]]
    count, length, _ = read_header(io.BytesIO(before), attr_start)
    table = attr_start + native._attribute_record_origin(before[attr_start:attr_start + 348], attr_size)[0]
    size = {"POINT": 93, "LINE": 57, "POLYGON": 40}[kind]
    geom, span = sections[8 if wp else 0]
    if (max(record_ids) >= count or table + count*length > attr_start + attr_size
            or (max(record_ids)+1)*size > span):
        raise BridgeError("DELETE_LAYOUT: missing geometry or attribute slots")
    mutable, changes = bytearray(before), []

    def change(offset, data, rid, group, name):
        original = before[offset:offset+len(data)]
        if original != data:
            mutable[offset:offset+len(data)] = data
            changes.append({"record_id": rid, "group": group, "field": name,
                            "offset": offset, "before": original.hex(), "after": data.hex()})

    for rid in record_ids:
        for group, offset in (("geometry", geom + rid*size), ("attributes", table + rid*length)):
            if before[offset] != 1:
                raise BridgeError("DELETE_LAYOUT: inconsistent active flags")
            change(offset, b'\0', rid, group, 'active')
    if wp:
        _remove_owners(before, sections, set(record_ids), set(active), change)
    change(header, struct.pack('<I', len(active)-len(record_ids)), None, "header", "active_count")
    return bytes(mutable), changes


def prepare_deletion(bridge: Bridge, file: str, expected_sha256: str,
                     record_ids: list[int], request_id: str) -> dict:
    path = bridge.owned_path(file)
    request_id = bridge.request_id(request_id)
    payload = {"kind": "DELETE", "file": str(path), "source_sha256": expected_sha256,
               "record_ids": record_ids, "format": "tombstone-with-native-count-v1"}
    payload_hash = sha(json_text(payload).encode())
    with bridge.connect() as db:
        if (old := bridge._existing(db, request_id, payload_hash)) is not None:
            return old
    snapshot = read_snapshot(path, expected_sha256=expected_sha256)
    before, reader, sections = snapshot.blob, snapshot.readonly_reader_facade(), snapshot.sections
    active = native_ids(reader)
    after, changes = _tombstones(before, sections, reader.shapeType, active, record_ids)
    deleted = set(record_ids)
    keep = [i for i, rid in enumerate(active) if rid not in deleted]
    with tempfile.TemporaryDirectory(dir=bridge.root / "work") as temp:
        candidate = Path(temp) / path.name
        candidate.write_bytes(after)
        _, check, check_sections = read_candidate(candidate)
        if (native_ids(check) != [active[i] for i in keep]
                or [g.wkb for g in check.geom] != [reader.geom[i].wkb for i in keep]
                or not check.data.equals(reader.data.iloc[keep])):
            raise BridgeError("DELETE_READBACK: surviving records changed")
        if reader.shapeType == "POLYGON" and all(
                struct.unpack_from('<i', before, sections[8][0]+rid*40+1)[0] > 1 for rid in active):
            from .topology import build_wp_dependency_graph
            build_wp_dependency_graph(after, check, check_sections)
    receipt = {"id": request_id, "kind": "DELETE", "source": str(path),
               "source_sha256": sha(before), "candidate_sha256": sha(after),
               "output": str(bridge.root / "deliverables/deletions" / request_id / path.name),
               "record_ids": record_ids, "count_before": len(active), "count_after": len(keep),
               "changes": changes, "changed_bytes": sum(a != b for a, b in zip(before, after)),
               "geometry_unchanged": False, "surviving_records_unchanged": True,
               "untargeted_bytes_unchanged": True, "compacted": False,
               "desktop_selection": "NOT_USED", "native_reopen": "NOT_VERIFIED"}
    bind_sidecar(receipt, snapshot.sidecar_bytes)
    return bridge._save_prepared(payload_hash, receipt, before, after)
