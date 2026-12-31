"""SQLite request metadata with immutable, digest-verified binary snapshots."""
from __future__ import annotations

from contextlib import closing, contextmanager
import hashlib
import json
from pathlib import Path
import re
import sqlite3
from threading import Lock
from typing import Iterator

from ..foundation import (BridgeError, CHUNK_SIZE, destination_path, file_identity,
                          json_text, owned_path, validate_request_id)
from ..object_store import ContentAddressedStore, copy_verified

_INLINE_LIMIT = 4096
_MARKER = re.compile(rb"CAS:([0-9a-f]{64})")
_initialized_databases: set[tuple[str, int, int]] = set()
_database_init_lock = Lock()
_SCHEMA = """CREATE TABLE IF NOT EXISTS commands (
    id TEXT PRIMARY KEY, payload_hash TEXT NOT NULL,
    state TEXT NOT NULL, source TEXT NOT NULL,
    before_blob BLOB NOT NULL, after_blob BLOB NOT NULL,
    changes TEXT NOT NULL, receipt TEXT NOT NULL)"""


def _reference(raw):
    marker = _MARKER.fullmatch(raw) if len(raw) == 68 else None
    return marker[1].decode('ascii') if marker else None


def _identity(path):
    dev, ino, _, _ = file_identity(path)
    return str(path), dev, ino


def ensure_ledger_db(db_path):
    """Initialize the shared WAL before a caller takes its own BEGIN IMMEDIATE fence.

    Preserve the eight-column layout: older native producers insert positional
    rows. A binary reference marker cannot collide with a MapGIS file header.
    """
    path = Path(db_path).resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    with _database_init_lock, closing(sqlite3.connect(path, timeout=15)) as db:
        key = _identity(path)
        # File IDs can be reused or a file truncated in place.
        exists = db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='commands'").fetchone()
        if not exists or key not in _initialized_databases:
            db.execute("PRAGMA journal_mode=WAL")
            with db:
                db.execute("BEGIN IMMEDIATE")
                db.execute(_SCHEMA)
            _initialized_databases.difference_update([k for k in _initialized_databases if k[0] == key[0]])
            _initialized_databases.add(key)
    return path


class SQLiteLedger:
    def __init__(self, root: str | Path):
        self.root = Path(root).resolve()
        for directory in ("work", "deliverables", "evidence"):
            (self.root / directory).mkdir(parents=True, exist_ok=True)
        self.db_path = ensure_ledger_db(self.root / "evidence" / "commands.sqlite3")
        self._store = ContentAddressedStore(self.root / "work" / "objects")

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        if not self.db_path.is_file() or _identity(self.db_path) not in _initialized_databases:
            ensure_ledger_db(self.db_path)
        db = sqlite3.connect(self.db_path, timeout=15)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA busy_timeout=15000")
            db.execute("PRAGMA synchronous=NORMAL")
            with db:
                yield db
        finally:
            db.close()

    def owned_path(self, value: str | Path) -> Path:
        return owned_path(self.root, value)

    def destination_path(self, value: str | Path) -> Path:
        return destination_path(self.root, value)

    @staticmethod
    def request_id(value: str) -> str:
        return validate_request_id(value)

    def _store_blob(self, data):
        if len(data) < _INLINE_LIMIT:
            return data
        return b"CAS:" + self._store.put_bytes(data).digest.encode("ascii")

    def _load_blob(self, raw_col, digest_col=None):
        digest = digest_col or _reference(raw_col)
        return self._store.read_bytes(digest) if digest else raw_col

    def _read_command_blobs(self, row):
        return tuple(self._load_blob(row[col], row[col + '_digest'] if col + '_digest' in row.keys() else None)
                     for col in ("before_blob", "after_blob"))

    def _receipt(self, row: sqlite3.Row) -> dict:
        receipt = json.loads(row["receipt"])
        for name, digest in receipt.pop("_cas_fields", {}).items():
            receipt[name] = json.loads(self._store.read_bytes(digest))
        return {**receipt, "state": row["state"]}

    def _existing(self, db, request_id, payload_hash):
        row = db.execute("SELECT payload_hash,state,receipt FROM commands WHERE id=?", (request_id,)).fetchone()
        if row is not None:
            if row['payload_hash'] != payload_hash:
                raise BridgeError("REQUEST_ID_CONFLICT: use a new request_id for different parameters")
            return self._receipt(row)

    def _save_prepared(self, payload_hash, receipt, before, after):
        """Seal both images and bulky immutable arrays before acquiring a writer."""
        compact = dict(receipt)
        changes = "[]"
        for name in ("changes", "feature_mapping"):
            if name not in compact:
                continue
            text = json_text(compact[name])
            if len(text) >= _INLINE_LIMIT:
                digest = self._store.put_bytes(text.encode("utf-8")).digest
                compact.setdefault("_cas_fields", {})[name] = digest
                del compact[name]
                text = json_text({"cas": digest})
            if name == "changes":
                changes = text
        values = (receipt["id"], payload_hash, "PREPARED", receipt["source"],
                  self._store_blob(before), self._store_blob(after), changes, json_text(compact))
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if (prior := self._existing(db, receipt["id"], payload_hash)) is not None:
                return prior
            db.execute("INSERT INTO commands VALUES (?,?,?,?,?,?,?,?)", values)
        return {**receipt, "state": "PREPARED"}

    def _stage_blob(self, db, rowid, staged, digest):
        """Stream even historical inline images that exceed the SQL value limit."""
        with db.blobopen("commands", "after_blob", rowid, readonly=True) as blob:
            reference = _reference(blob.read()) if len(blob) == 68 else None
            if reference is None:
                blob.seek(0)
                copy_verified(blob, staged, digest, len(blob), staged.parent)
                return
        if reference != digest:
            raise BridgeError("Output readback failed: inconsistent CAS reference")
        self._store.copy_to(reference, staged)

    @staticmethod
    def _blob_digest(db: sqlite3.Connection, rowid: int, column: str) -> str:
        digest = hashlib.sha256()
        with db.blobopen("commands", column, rowid, readonly=True) as blob:
            if len(blob) == 68:
                reference = _reference(blob.read())
                if reference:
                    return reference
                blob.seek(0)
            while chunk := blob.read(CHUNK_SIZE):
                digest.update(chunk)
        return digest.hexdigest()

    def _candidate_digest(self, db: sqlite3.Connection, row: sqlite3.Row, receipt: dict) -> str:
        # Older rows may omit the recorded digest. Read their BLOB incrementally
        # only when a saved output actually needs verification.
        digest = receipt.get("candidate_sha256")
        if isinstance(digest, str) and re.fullmatch(r"[0-9a-f]{64}", digest):
            return digest
        return self._blob_digest(db, row["command_rowid"], "after_blob")

    @staticmethod
    def _epoch(db: sqlite3.Connection) -> int:
        if db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='publisher_state'").fetchone():
            row = db.execute("SELECT epoch FROM publisher_state WHERE scope='commands'").fetchone()
            if row is not None:
                return row["epoch"]
        return 0

    def current_epoch(self) -> int:
        with self.connect() as db:
            return self._epoch(db)

    def advance_epoch(self) -> int:
        """Acquire a newer publication fence, serialized with any in-flight apply."""
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("CREATE TABLE IF NOT EXISTS publisher_state (scope TEXT PRIMARY KEY, epoch INTEGER NOT NULL)")
            epoch = self._epoch(db) + 1
            db.execute("INSERT INTO publisher_state(scope,epoch) VALUES ('commands',?) "
                       "ON CONFLICT(scope) DO UPDATE SET epoch=excluded.epoch", (epoch,))
        return epoch

    def cancel(self, request_id: str) -> dict:
        self.request_id(request_id)
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT state,receipt FROM commands WHERE id=?", (request_id,)).fetchone()
            if not row:
                raise BridgeError("Unknown request_id")
            if row["state"] != "PREPARED" or Path(json.loads(row["receipt"])["output"]).exists():
                raise BridgeError("An applied or uncertain request must be reconciled, not cancelled")
            db.execute("UPDATE commands SET state='CANCELLED' WHERE id=?", (request_id,))
        return {"id": request_id, "state": "CANCELLED"}
