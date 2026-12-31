"""Read command status, including verification of the published files."""
from pathlib import Path

from ..artifacts import bundle_status
from ..foundation import BridgeError, file_sha256
from ..io.crs_sidecar import _sidecar_snapshot, sidecar_path
from .sqlite_ledger import SQLiteLedger


def _matches(output, digest, receipt):
    if not output.is_file() or output.is_symlink() or file_sha256(output) != digest:
        return False
    if 'source_sidecar_sha256' in receipt:
        try:
            return _sidecar_snapshot(sidecar_path(output))[0][2] == receipt.get('sidecar_sha256')
        except BridgeError:
            return False
    return True


class RequestLedger(SQLiteLedger):
    def status(self, request_id: str) -> dict:
        self.request_id(request_id)
        with self.connect() as db:
            row = db.execute("SELECT rowid AS command_rowid,id,state,receipt FROM commands WHERE id=?",
                             (request_id,)).fetchone()
            if not row:
                raise BridgeError("Unknown request_id")
            result = self._receipt(row)
            if result.get('kind') == 'BUNDLE':
                return bundle_status(db, row)
            output = Path(result["output"])
            result["output_exists"] = output.exists()
            result["output_matches"] = _matches(output, self._candidate_digest(db, row, result), result)
            if result["state"] == "APPLIED" and not result["output_matches"]:
                result["state"] = "OUTPUT_CHANGED"
            return result
