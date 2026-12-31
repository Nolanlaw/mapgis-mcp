"""Saved-file inspection, work copies and independent candidate comparisons."""
from __future__ import annotations

import json
import os
from pathlib import Path
import struct
import tempfile

from ..foundation import BridgeError, file_sha256, json_text, sha
from ..io.crs_sidecar import _sidecar_snapshot, output_sidecar_bytes, sidecar_path
from ..io.native import stale_attribute_headers
from ..snapshot import read_candidate, read_snapshot


class InspectionService:
    def inspect(self, file: str, offset: int = 0, limit: int = 10, *,
                fields: list[str] | None = None, include_style: bool = True,
                summary_only: bool = False, compact: bool = False) -> dict:
        if type(offset) is not int or type(limit) is not int or not 0 <= offset or not 1 <= limit <= 100:
            raise BridgeError("offset must be nonnegative; limit must be 1-100")
        if any(type(flag) is not bool for flag in (include_style, summary_only, compact)):
            raise BridgeError("INVALID_TOOL_ARGUMENTS: boolean inspection flags required")
        snapshot = read_snapshot(Path(file))
        if fields is not None and (not isinstance(fields, list) or any(
                not isinstance(k, str) or k not in snapshot.attr_columns for k in fields)):
            raise BridgeError("INVALID_FIELD: expected a list of existing attribute names")
        blob, ids = snapshot.blob, snapshot.ids
        rows = []
        if not summary_only:
            indices = range(offset, min(offset + limit, len(ids)))
            attributes = snapshot.batch_attributes(indices, fields) if indices else ()
            for i, attrs in zip(indices, attributes):
                geometry = snapshot.geometries[i]
                if compact:
                    attrs = {k: v for k, v in attrs.items() if v is not None and v != ""}
                row = {"record_id": ids[i], "attributes": attrs}
                if include_style:
                    style = snapshot.row_style(i) if compact else snapshot.inspect_style(i)
                    row["style"] = {k: v for k, v in style.items() if v is not None} if compact else style
                row.update(geometry_type=geometry.geom_type, valid=bool(geometry.is_valid),
                           bounds=list(geometry.bounds))
                if snapshot.shape_type == "POINT":
                    text = snapshot.annotation_text(ids[i])
                    if not compact or text is not None:
                        row["text"] = text
                rows.append(row)
        effective_crs = snapshot.effective_crs
        contract = snapshot.crs_contract
        result = {"path": str(snapshot.path), "sha256": snapshot.blob_sha256, "bytes": len(blob),
                  "type": snapshot.shape_type, "count": len(ids),
                  "crs": effective_crs.to_wkt() if effective_crs else None,
                  **({'crs_sidecar': contract} if contract is not None else {}),
                  "coordinate_context": {"projection_index": blob[109], "ellipsoid_index": blob[110],
                                         "stored_map_scale": struct.unpack_from("<d", blob, 143)[0],
                                         "unit": "NOT_VERIFIED"},
                  "bounds": list(snapshot.bbox), "fields": list(snapshot.fields),
                  "rows": rows, "next_offset": offset + len(rows) if offset + len(rows) < len(ids) else None}
        if summary_only:
            result.update(summary_only=True, sample_record_ids=list(ids[:10]), next_offset=None)
        if not compact:
            result.update(selection_source="EXPLICIT_PHYSICAL_RECORDS_NOT_DESKTOP_SELECTION",
                          warnings=(["CRS and units require the originating MapGIS index tables."]
                                    if not effective_crs else []) + stale_attribute_headers(blob),
                          native_rendering="NOT_VERIFIED_BY_FILE_READ")
        return result

    def copy(self, source: str, request_id: str) -> dict:
        request_id = self.request_id(request_id)
        path = Path(source).resolve(strict=True)
        snapshot = read_snapshot(path)
        blob, digest = snapshot.blob, snapshot.blob_sha256
        sidecar, sidecar_sha = snapshot.sidecar_bytes, snapshot.sidecar_sha256
        directory = self.destination_path(self.root / "deliverables" / "workspaces" / request_id)
        target = directory / path.name
        target_sidecar = sidecar_path(target)
        directory.parent.mkdir(parents=True, exist_ok=True)

        def existing_copy():
            receipt_path = directory / "source.json"
            if not receipt_path.exists():
                raise BridgeError("Copy outcome is incomplete; inspect the existing directory")
            receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
            if receipt["source"] != str(path) or receipt["source_sha256"] != digest:
                raise BridgeError("request_id was already used for a different source state")
            changed = "Existing work copy changed; refusing to replace it"
            if (receipt["path"] != str(target) or target.resolve() != target or not target.is_file()
                    or file_sha256(target) != digest or receipt.get("sidecar_sha256") != sidecar_sha):
                raise BridgeError(changed)
            if sidecar is None:
                if os.path.lexists(target_sidecar) or "crs_sidecar" in receipt:
                    raise BridgeError(changed)
            elif (receipt.get("crs_sidecar") != str(target_sidecar) or target_sidecar.is_symlink()
                  or not target_sidecar.is_file() or file_sha256(target_sidecar) != sidecar_sha):
                raise BridgeError(changed)
            return receipt

        if os.path.lexists(directory):
            return existing_copy()
        receipt = {"source": str(path), "source_sha256": digest, "path": str(target),
                   "sha256": digest, "count": len(snapshot.ids), "type": snapshot.shape_type}
        if sidecar is not None:
            receipt.update(crs_sidecar=str(target_sidecar), sidecar_sha256=sidecar_sha)
        with tempfile.TemporaryDirectory(prefix=".copy-", dir=directory.parent) as staged:
            for name, content in ((target.name, blob), (target_sidecar.name, sidecar),
                                  ("source.json", json_text(receipt).encode("utf-8"))):
                if content is not None:
                    with (Path(staged) / name).open("xb") as stream:
                        stream.write(content)
                        stream.flush()
                        os.fsync(stream.fileno())
            if (file_sha256(Path(staged)/target.name) != digest or
                    _sidecar_snapshot(Path(staged)/target_sidecar.name)[1] != sidecar):
                raise BridgeError("Copy readback failed")
            try:
                os.rename(staged, directory)
            except OSError:
                if not os.path.lexists(directory):
                    raise
                return existing_copy()
        return receipt

    def verify_output(self, request_id: str, file: str) -> dict:
        """Compare a native-saved file against this request's immutable candidate."""
        from ..comparison import compare_native_files

        self.request_id(request_id)
        with self.connect() as db:
            row = db.execute("SELECT rowid AS command_rowid,state,receipt FROM commands WHERE id=?",
                             (request_id,)).fetchone()
            if row is None or row["state"] != "APPLIED":
                raise BridgeError("Verification requires a previously applied request")
            receipt = self._receipt(row)
            if receipt.get('kind') in ('BUNDLE','NATIVE_PLOT'):
                raise BridgeError('NATIVE_VECTOR_REQUEST_REQUIRED: use get_request for artifact member hashes')
            raw = db.execute("SELECT after_blob FROM commands WHERE id=?", (request_id,)).fetchone()[0]
            candidate = self._load_blob(raw)
        actual = Path(file).resolve(strict=True)
        with tempfile.TemporaryDirectory(prefix="verify-request-", dir=self.root / "work") as folder:
            baseline = Path(folder) / Path(receipt["output"]).name
            baseline.write_bytes(candidate)
            if (side := output_sidecar_bytes(receipt)) is not None:
                sidecar_path(baseline).write_bytes(side)
            comparison = compare_native_files(str(baseline), str(actual), before_native_data=read_candidate(baseline))
        # The baseline is the persisted BLOB; its temporary path is not a resource.
        comparison["before"]["path"] = None
        return {"id": request_id, "kind": receipt.get("kind", "PATCH"), "file": str(actual),
                "candidate_sha256": sha(candidate), "candidate_source": "persisted request candidate",
                "matches_candidate_records": comparison["records_equal"] and not comparison["metadata_changes"],
                "comparison": comparison, "native_reopen": "NOT_VERIFIED",
                "warnings": stale_attribute_headers(actual.read_bytes()),
                "scope": "saved disk records, text, graphic parameters and coordinate header; native session requires separate binding"}
