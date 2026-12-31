"""Content-keyed SQLite indexes with per-statement execution budgets."""

from __future__ import annotations

import datetime as dt
import sqlite3
from collections import OrderedDict
from concurrent.futures import Future
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from threading import Lock

import pandas as pd

from ..foundation import CACHE_MANAGER, BridgeError
from ..foundation.scalars import safe_scalar
from ..snapshot import read_snapshot

_SQL_TYPES = {
    'integer': 'INTEGER',
    'boolean': 'INTEGER',
    'floating': 'REAL',
    'date': 'DATE',
    'datetime64': 'TIMESTAMP',
    'datetime': 'TIMESTAMP',
    'time': 'TIME',
}
_READ_ACTIONS = frozenset(
    (sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION, sqlite3.SQLITE_RECURSIVE)
)
_QUERY_MAX_BYTES = 64 * 1024**2
_QUERY_CACHE = OrderedDict()
_QUERY_LOCK = Lock()


def _authorize_read(action, first, second, db_name, trigger_name):
    if action not in _READ_ACTIONS:
        return sqlite3.SQLITE_DENY
    if action == sqlite3.SQLITE_FUNCTION and (second or '').casefold() in (
        'load_extension',
        'enable_load_extension',
    ):
        return sqlite3.SQLITE_DENY
    return sqlite3.SQLITE_OK


def _sql_scalar(value):
    if value is None or pd.isna(value):
        return None
    if isinstance(value, dt.datetime):
        return value.isoformat(' ')
    if isinstance(value, dt.time):
        return value.isoformat(timespec='microseconds')
    if isinstance(value, dt.date):
        return value.isoformat()
    return value.item() if hasattr(value, 'item') else value


@dataclass
class _QueryIndex:
    connection: sqlite3.Connection
    size: int
    lock: Lock = field(default_factory=Lock)
    users: int = 0
    retired: bool = False

    def retire(self):
        self.retired = True
        if not self.users:
            self.connection.close()


def _build_query_index(snapshot):
    conn = sqlite3.connect(':memory:', check_same_thread=False, cached_statements=16)
    try:
        # SQLite identifiers cannot be bound parameters. Quote each identifier
        # and restrict type names to a fixed list. All values are bound below.
        definitions = ['"__record_id" INTEGER']
        columns = [snapshot.ids]
        for key, array in zip(snapshot.attr_columns, snapshot._attribute_arrays, strict=True):
            name = key.replace('"', '""')
            dtype = pd.api.types.infer_dtype(array, skipna=True)
            affinity = _SQL_TYPES.get(dtype, 'TEXT')
            definitions.append(f'"{name}" {affinity}')
            values = pd.Series(array).tolist() if array.dtype.kind == 'M' else array.tolist()
            columns.append(values if array.dtype.kind in 'iub' else map(_sql_scalar, values))
        conn.execute('PRAGMA temp_store=MEMORY')
        conn.execute('CREATE TABLE features (' + ', '.join(definitions) + ')')
        placeholders = ','.join('?' for _ in columns)
        conn.executemany(f'INSERT INTO features VALUES ({placeholders})', zip(*columns, strict=True))
        conn.execute('CREATE INDEX features_record_id ON features("__record_id")')
        conn.commit()
        size = (
            conn.execute('PRAGMA page_count').fetchone()[0] * conn.execute('PRAGMA page_size').fetchone()[0]
        )
        conn.execute('PRAGMA query_only=ON')
        conn.set_authorizer(_authorize_read)
        return _QueryIndex(conn, size)
    except BaseException:
        conn.close()
        raise


@dataclass
class _Build:
    result: Future = field(default_factory=Future)
    users: int = 1


# services.cache_adapters registers attribute_query on snapshot import. It
# visits the facade's aliases under _QUERY_LOCK and retires leased connections.
_BUILDING = {}


def clear_attribute_query_cache():
    with _QUERY_LOCK:
        for entry in _QUERY_CACHE.values():
            entry.retire()
        _QUERY_CACHE.clear()
        _BUILDING.clear()


def _publish_index(key, generation, flight, entry):
    # The manager must always precede the member lock. Pin all waiters before
    # eviction, including for oversized indexes and builds spanning a clear.
    with CACHE_MANAGER.publishing(generation) as current:
        with _QUERY_LOCK:
            live = _BUILDING.get(key) is flight
            if live:
                del _BUILDING[key]
            entry.users = flight.users
            if current and live and entry.size <= _QUERY_MAX_BYTES:
                _QUERY_CACHE[key] = entry
                while len(_QUERY_CACHE) > 16 or sum(e.size for e in _QUERY_CACHE.values()) > _QUERY_MAX_BYTES:
                    _QUERY_CACHE.popitem(last=False)[1].retire()
            else:
                entry.retire()
        if not entry.retired:
            CACHE_MANAGER.touch("attribute_query")
            CACHE_MANAGER.enforce_global_budget()


def _acquire(snapshot, generation, build):
    key = snapshot.blob_sha256, snapshot.attr_columns
    with _QUERY_LOCK:
        entry = _QUERY_CACHE.get(key)
        if entry is not None:
            _QUERY_CACHE.move_to_end(key)
            entry.users += 1
        else:
            flight = _BUILDING.get(key)
            leader = flight is None
            if leader:
                _BUILDING[key] = flight = _Build()
            else:
                flight.users += 1
    if entry is not None:
        CACHE_MANAGER.touch("attribute_query")
        return entry
    if not leader:
        return flight.result.result()
    try:
        entry = build(snapshot)
        _publish_index(key, generation, flight, entry)
    except BaseException as exc:
        with _QUERY_LOCK:
            if _BUILDING.get(key) is flight:
                del _BUILDING[key]
        flight.result.set_exception(exc)
        raise
    flight.result.set_result(entry)
    return entry


@contextmanager
def _query_index(snapshot, generation, build):
    entry = _acquire(snapshot, generation, build)
    try:
        with entry.lock:
            yield entry.connection
    finally:
        with _QUERY_LOCK:
            entry.users -= 1
            if entry.retired and not entry.users:
                entry.connection.close()


def query_attributes(file: str, expected_sha256: str, sql: str, limit: int, *, build) -> dict:
    """Execute one budgeted, read-only statement on a content-bound database."""
    generation = CACHE_MANAGER.generation()
    snapshot = read_snapshot(Path(file), expected_sha256=expected_sha256)
    actual_sha = snapshot.blob_sha256
    if actual_sha != expected_sha256:
        raise BridgeError("STALE_SOURCE: inspect the current native file first")
    if type(limit) is not int or not 0 <= limit <= 100000:
        raise BridgeError("LIMIT: integer in 0..100000 required")
    if any(col.casefold() == "__record_id" for col in snapshot.attr_columns):
        raise BridgeError("RESERVED_COLUMN: attribute name '__record_id' is reserved")

    steps = 0

    def progress():
        nonlocal steps
        steps += 1
        return int(steps > 2000)

    try:
        with _query_index(snapshot, generation, build) as conn:
            cursor = conn.cursor()
            conn.set_progress_handler(progress, 1000)
            try:
                cursor.execute(sql)
                rows = cursor.fetchmany(limit + 1)
                columns = [col[0] for col in cursor.description] if cursor.description else []
            finally:
                conn.set_progress_handler(None, 0)
                cursor.close()
    except sqlite3.Error as exc:
        raise BridgeError(f"SQL_QUERY_FAILED: {exc}") from exc
    truncated = len(rows) > limit
    converted_rows = [[safe_scalar(v) for v in row] for row in rows[:limit]]

    return {
        "source_sha256": actual_sha,
        "columns": columns,
        "rows": converted_rows,
        "row_count": len(converted_rows),
        "limit": limit,
        "truncated": bool(truncated),
    }
