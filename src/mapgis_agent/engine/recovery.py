"""Inverse patches with immutable snapshots for whole-file changes."""
from __future__ import annotations

import io
import json
from pathlib import Path
import struct
import tempfile

from pymapgis import Reader, reader as native

from ..attribute_codec import read_header
from ..foundation import BridgeError, json_text, scalar, sha
from ..io.crs_sidecar import bind_sidecar
from ..io.native import layout_signature, native_ids
from ..snapshot import read_candidate, read_native
from .patch import style_location


class RecoveryEngine:
    def recover(self, applied_request: str, later_file: str, expected_sha256: str, request_id: str) -> dict:
        later_path = self.owned_path(later_file)
        request_id = self.request_id(request_id)
        payload_hash = sha(json_text({"kind": "RECOVERY", "applied_request": applied_request,
                                     "later_file": str(later_path), "sha256": expected_sha256}).encode())
        with self.connect() as db:
            if (prior := self._existing(db, request_id, payload_hash)) is not None:
                return prior
            original = db.execute("SELECT state,receipt FROM commands WHERE id=?", (applied_request,)).fetchone()
            if original is None or original["state"] != "APPLIED":
                raise BridgeError("Recovery requires a previously applied request")
            kind = json.loads(original["receipt"]).get("kind")
            if kind in ("NATIVE_PLOT","BUNDLE"):
                raise BridgeError("Plot output is a new artifact; its input files were preserved")
            original = db.execute("SELECT changes,before_blob,after_blob FROM commands WHERE id=?",
                                  (applied_request,)).fetchone()
            original_before, original_after = self._read_command_blobs(original)
            later, later_reader, later_entries = read_native(later_path)
            if sha(later) != expected_sha256:
                raise BridgeError("STALE_SOURCE: later file changed")
            recovered = bytearray(later)
            changes = json.loads(original["changes"])
            if isinstance(changes, dict) and 'cas' in changes:
                changes = json.loads(self._store.read_bytes(changes['cas']))
            pristine_native_snapshot = (kind == "NATIVE"
                                        and not changes and original_before != original_after)
            if pristine_native_snapshot:
                if later != original_after:
                    raise BridgeError("NATIVE_RECOVERY_CONFLICT: structural rollback requires the unchanged saved candidate")
                changes = [{"offset": 0, "before": "CAS:" + self._store.put_bytes(original_before).digest,
                            "after": "CAS:" + self._store.put_bytes(original_after).digest, "record_id": None,
                            "group": "native", "field": "pristine_saved_snapshot"}]
            structural = layout_signature(later) != layout_signature(original_after)
            if kind == "NATIVE" and (
                    structural or (not changes and original_before != original_after)):
                raise BridgeError("NATIVE_RECOVERY_REQUIRES_SAME_LAYOUT: use the preserved source snapshot")
            if structural:
                if kind == "DELETE":
                    raise BridgeError("DELETE_RECOVERY_REQUIRES_SAME_LAYOUT: native compaction or rebuilding changed the slots")
                changes = self._relocate_recovery(original_after, later, later_reader,
                                                   later_entries, changes, later_path.suffix)
            inverse = []
            for item in changes:
                start = item["offset"]
                before, after = self._change_bytes(item["before"]), self._change_bytes(item["after"])
                if later[start:start + len(after)] != after:
                    raise BridgeError("FIELD_CONFLICT: later work changed the same field; no overwrite")
                recovered[start:start + len(after)] = before
                if start == 0 and item.get("group") == "native" and not item["before"].startswith("CAS:"):
                    inverse.append({**item, "before": "CAS:" + self._store.put_bytes(after).digest,
                                    "after": "CAS:" + self._store.put_bytes(before).digest})
                else:
                    inverse.append({**item, "before": item["after"], "after": item["before"]})
            receipt = {"id": request_id, "kind": "RECOVERY", "source": str(later_path),
                       "source_sha256": sha(later), "candidate_sha256": sha(recovered),
                       "output": str(self.root / "deliverables" / "recoveries" / request_id / later_path.name),
                       "changes": inverse, "retained_later_independent_bytes": True,
                       "recovery_mapping": ("pristine_native_snapshot" if pristine_native_snapshot else
                                            "unique_unchanged_physical_record" if structural else "same_layout_byte_spans"),
                       "native_reopen": "NOT_VERIFIED"}
        bind_sidecar(receipt, getattr(later_reader, '_bridge_sidecar_bytes', None))
        return self._save_prepared(payload_hash, receipt, later, bytes(recovered))

    def _change_bytes(self, encoded):
        if encoded.startswith('CAS:'):
            return self._store.read_bytes(encoded[4:])
        return bytes.fromhex(encoded)

    def _relocate_recovery(self, original_blob: bytes, later: bytes, reader: Reader,
                           entries: list, changes: list[dict], suffix: str) -> list[dict]:
        """Handle changed storage without guessing through renumbering or clones.

        The same physical slot must still have its exact geometry and untouched
        attributes, and that semantic identity must be unique in the later file.
        Only field spans are relocated; all newer geometry and bytes stay intact.
        """
        with tempfile.TemporaryDirectory(dir=self.root / 'work') as temp:
            source = Path(temp) / ('recorded-after' + suffix)
            source.write_bytes(original_blob)
            _, original, _ = read_candidate(source)
        if original.shapeType != reader.shapeType or original.fields != reader.fields:
            raise BridgeError('STRUCTURAL_CONFLICT: native type or attribute schema changed')
        old_ids, new_ids = native_ids(original), native_ids(reader)
        for record in {change['record_id'] for change in changes}:
            if record not in old_ids or record not in new_ids:
                raise BridgeError('STRUCTURAL_CONFLICT: recovery target was deleted or renumbered')
            old_index, new_index = old_ids.index(record), new_ids.index(record)
            changed_attributes = {change['field'] for change in changes
                                  if change['record_id'] == record and change['group'] == 'attributes'}
            fields = [field for field in original.data.columns if field not in changed_attributes]
            old_values = [scalar(original.data.iloc[old_index][field]) for field in fields]
            matches = [new_ids[index] for index, geom in enumerate(reader.geom)
                       if geom.equals(original.geom[old_index])
                       and [scalar(reader.data.iloc[index][field]) for field in fields] == old_values]
            if matches != [record] or reader.geom[new_index].wkb != original.geom[old_index].wkb:
                raise BridgeError('STRUCTURAL_CONFLICT: changed or ambiguous record identity')
        attr_start, attr_size = entries[native._ATTR_HEADER_INDEX[reader.shapeType]]
        stream = io.BytesIO(later)
        count, length, fields = read_header(stream, attr_start)
        table_start = attr_start + native._attribute_record_origin(later[attr_start:attr_start + 348], attr_size)[0]
        if length <= 0 or table_start + count * length > attr_start + attr_size:
            raise BridgeError('STRUCTURAL_CONFLICT: invalid attribute storage')
        field_map = {field.name: field for field in fields}
        if len(field_map) != len(fields):
            raise BridgeError('STRUCTURAL_CONFLICT: duplicate attribute descriptors')
        relocated = []
        for change in changes:
            record, name = change['record_id'], change['field']
            width = len(self._change_bytes(change['after']))
            if change['group'] == 'style':
                section, size, offset, fmt = style_location(reader.shapeType, name, later, entries, record)
                if struct.calcsize('<' + fmt) != width or (record + 1) * size > entries[section][1]:
                    raise BridgeError('STRUCTURAL_CONFLICT: graphic parameter storage changed')
                start = entries[section][0] + record * size + offset
            elif change['group'] == 'attributes' and name in field_map:
                field = field_map[name]
                following = min((f.offset for f in fields if f.offset > field.offset), default=length)
                if record >= count or field.offset < 0 or width > following - field.offset:
                    raise BridgeError('STRUCTURAL_CONFLICT: attribute storage changed')
                start = table_start + record * length + field.offset
            else:
                raise BridgeError('STRUCTURAL_CONFLICT: unknown recorded field')
            if start < 817 or start + width > len(later):
                raise BridgeError('STRUCTURAL_CONFLICT: relocated field is outside the file')
            relocated.append({**change, 'offset': start})
        return relocated
