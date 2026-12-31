"""Read and verify outside the writer lock, then fence the directory rename."""
from __future__ import annotations

import os
from pathlib import Path
import tempfile

from ..artifacts import apply_bundle, _check_source
from ..foundation import BridgeError, CACHE_MANAGER, file_identity, file_sha256, sha
from ..io.crs_sidecar import (check_source_sidecar, output_sidecar_bytes, read_crs_sidecar,
                              sidecar_path, _sidecar_snapshot)
from ..io.eps_verify import validate_eps
from ..ledger.requests import RequestLedger, _matches
from ..snapshot import warm_snapshot


def _check_sources(row, receipt, before_sha):
    try:
        if file_sha256(row["source"]) != before_sha:
            raise BridgeError("STALE_SOURCE: source changed after preview")
        for item in receipt.get("sources", ()):
            _check_source(item)
    except OSError as exc:
        raise BridgeError("STALE_SOURCE: input disappeared") from exc
    check_source_sidecar(receipt)


def _stage_bytes(path, data):
    with path.open("xb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())


class PublicationService(RequestLedger):
    def _publication_row(self, db, request_id, expected_epoch):
        if expected_epoch is not None:
            epoch = self._epoch(db)
            if type(expected_epoch) is not int or expected_epoch != epoch:
                raise BridgeError(f"STALE_PUBLISHER_EPOCH: active epoch is {epoch}")
        row = db.execute("SELECT rowid AS command_rowid,id,source,state,receipt FROM commands WHERE id=?",
                         (request_id,)).fetchone()
        if not row:
            raise BridgeError("Unknown request_id")
        if row["state"] == "CANCELLED":
            raise BridgeError("This request was cancelled")
        if row["state"] not in ("PREPARED", "APPLIED"):
            raise BridgeError("Request is not prepared; reconcile its native execution first")
        return row

    def _publication_fence(self, db, row, expected_epoch):
        db.execute("BEGIN IMMEDIATE")
        current = self._publication_row(db, row['id'], expected_epoch)
        if any(current[k] != row[k] for k in ('command_rowid', 'source', 'receipt')):
            raise BridgeError("REQUEST_ID_CONFLICT: prepared command changed")
        return current

    def _stage_command(self, db, row, receipt, staged, digest):
        self._stage_blob(db, row["command_rowid"], staged, digest)
        side = output_sidecar_bytes(receipt)
        if side is not None:
            _stage_bytes(sidecar_path(staged), side)
        parsed = None
        if receipt.get("kind") == "NATIVE_PLOT":
            validate_eps(staged, receipt["view"]["paper_mm"])
        else:
            parsed = self._parse_candidate(staged.read_bytes(), staged)
            if sha(parsed[0]) != digest:
                raise BridgeError("Output readback failed")
            if side is not None:
                read_crs_sidecar(staged, file_bytes=parsed[0])
        if not _matches(staged, digest, receipt):
            raise BridgeError("Output readback failed")
        return parsed, side

    def _existing_output(self, db, row, receipt, output, digest):
        if self.destination_path(receipt["output"]) != output:
            raise BridgeError("OUTPUT_CONFLICT: output path resolves to a different location")
        if os.path.lexists(output):
            if not _matches(output, digest, receipt):
                raise BridgeError("OUTPUT_CONFLICT: existing output changed; not replacing or replaying")
            if row["state"] != "APPLIED":
                db.execute("UPDATE commands SET state='APPLIED' WHERE id=?", (row["id"],))
            return {**receipt, "state": "APPLIED", "reconciled_existing_output": True}
        if row["state"] == "APPLIED":
            raise BridgeError("OUTPUT_MISSING: previously applied output was removed; use a new request")
        if os.path.lexists(output.parent):
            raise BridgeError("INCOMPLETE_OUTPUT: inspect the existing request directory")

    def apply(self, request_id: str, expected_epoch: int | None = None) -> dict:
        self.request_id(request_id)
        started = CACHE_MANAGER.generation()
        with self.connect() as db:
            row = self._publication_row(db, request_id, expected_epoch)
            receipt = self._receipt(row)
            if receipt.get('kind') == 'BUNDLE':
                return apply_bundle(self, db, row, expected_epoch=expected_epoch)
            output = self.destination_path(receipt["output"])
            if output != Path(receipt["output"]):
                raise BridgeError("OUTPUT_CONFLICT: output path resolves to a different location")
            digest = self._candidate_digest(db, row, receipt)
            if os.path.lexists(output.parent) or row["state"] == "APPLIED":
                current = self._publication_fence(db, row, expected_epoch)
                existing = self._existing_output(db, current, receipt, output, digest)
                if existing:
                    return existing
                raise BridgeError("OUTPUT_MISSING: publication directory changed")
            before_sha = self._blob_digest(db, row["command_rowid"], "before_blob")
            _check_sources(row, receipt, before_sha)
            output.parent.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(prefix=".single-publishing-", dir=output.parent.parent) as folder:
                staged = Path(folder) / output.name
                parsed, side = self._stage_command(db, row, receipt, staged, digest)
                identity = file_identity(staged)
                current = self._publication_fence(db, row, expected_epoch)
                if (existing := self._existing_output(db, current, receipt, output, digest)):
                    return existing
                _check_sources(row, receipt, before_sha)
                if (identity != file_identity(staged) or
                        _sidecar_snapshot(sidecar_path(staged))[1] != side):
                    raise BridgeError("Output staging changed")
                os.replace(folder, output.parent)
                db.execute("UPDATE commands SET state='APPLIED' WHERE id=?", (request_id,))
        if parsed is not None:
            warm_snapshot(output, *parsed, sidecar_bytes=side, started_generation=started)
        return {**receipt, "state": "APPLIED", "reconciled_existing_output": False}
