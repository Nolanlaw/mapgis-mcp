"""Content-verified snapshots and generation-fenced native parsing."""
from __future__ import annotations

from collections import OrderedDict
import copy
import json
from pathlib import Path
from threading import RLock

from pymapgis import Reader

from .attribute_codec import Reader as AttributeReader
from .foundation import BridgeError, CACHE_MANAGER, CHUNK_SIZE, sha
from .io.crs_sidecar import _sidecar_snapshot, read_crs_sidecar, sidecar_path
from .io.fast_codec import _DeferredReader
from .io.native import _filter_deleted_rows, _section_entries
from .io.snapshot_data import ImmutableNativeSnapshot, _snapshot, snapshot_from_parsed
from .services.cache_adapters import register_native_caches

_DEFAULT_ATTRIBUTE_READER = AttributeReader
_MAX_BYTES = 128 * 1024**2
_MAX_ENTRIES = 128


def clear_native_cache() -> None:
    CACHE_MANAGER.clear_all()


def _parse_native_bytes(blob: bytes, path: Path) -> tuple[bytes, Reader, list[tuple[int, int]]]:
    return _parse_reader(blob, path, "strict")


def _parse_reader(blob, path, encoding_policy):
    sections = _section_entries(blob)
    factory = _DeferredReader if AttributeReader is _DEFAULT_ATTRIBUTE_READER else AttributeReader
    options = {} if encoding_policy == "strict" else {"encoding_policy": encoding_policy}
    reader = factory(path, make_valid=False, read_graphic_params=True, blob=blob, **options)
    if not hasattr(reader, '_bridge_physical_ids'):
        _filter_deleted_rows(blob, reader, sections)
        from .point_primitives import decode
        decode(blob, reader, sections)
    if len(reader.geom) != len(reader.data):
        raise BridgeError("Geometry/attribute row mapping is inconsistent")
    return blob, reader, sections


def read_native(path: Path) -> tuple[bytes, Reader, list[tuple[int, int]]]:
    snapshot = read_snapshot(path)
    return snapshot.blob, snapshot.clone_reader(), list(snapshot.sections)


def read_candidate(path):
    """Independent validation only. Temporary filenames must not become cache keys."""
    snapshot = read_snapshot(path, cache=False)
    return snapshot.blob, snapshot.clone_reader(), list(snapshot.sections)


class SnapshotCache:
    def __init__(self, max_bytes=_MAX_BYTES, max_entries=_MAX_ENTRIES):
        self._lock = RLock()
        self._entries = OrderedDict()
        self.clear()
        self.configure(max_bytes, max_entries)

    def configure(self, max_bytes, max_entries):
        if any(type(n) is not int or n < 0 for n in (max_bytes, max_entries)):
            raise ValueError('Snapshot cache limits must be nonnegative integers')
        with self._lock:
            self.max_bytes, self.max_entries = max_bytes, max_entries
            self._trim()

    def clear(self):
        with self._lock:
            self._entries.clear()
            self._bytes = self._hits = self._misses = self._evictions = self._warm_inserts = 0

    def _trim(self):
        while self._bytes > self.max_bytes or len(self._entries) > self.max_entries:
            if (len(self._entries) == 1 and self.max_entries and self.max_bytes == _MAX_BYTES
                    and self._bytes <= CACHE_MANAGER.global_limit_bytes):
                break
            _, old = self._entries.popitem(last=False)
            self._bytes -= old.estimated_bytes
            self._evictions += 1

    def get(self, key):
        with self._lock:
            value = self._entries.get(key)
            if value is None:
                self._misses += 1
            else:
                self._hits += 1
                self._entries.move_to_end(key)
            return value

    def put(self, snapshot, *, warm=False):
        key = (str(snapshot.path), snapshot.blob_sha256, snapshot.sidecar_sha256,
               getattr(snapshot._reader, 'encoding_policy', 'strict'))
        with self._lock:
            if key in self._entries:
                self._entries.move_to_end(key)
                return self._entries[key]
            limit = CACHE_MANAGER.global_limit_bytes if self.max_bytes == _MAX_BYTES else self.max_bytes
            if snapshot.estimated_bytes <= limit and self.max_entries:
                self._entries[key] = snapshot
                self._bytes += snapshot.estimated_bytes
                self._warm_inserts += int(warm)
                self._trim()
            return snapshot

    def evict(self, target_bytes):
        with self._lock:
            target = self._bytes - target_bytes
            while self._entries and self._bytes > target:
                _, old = self._entries.popitem(last=False)
                self._bytes -= old.estimated_bytes
                self._evictions += 1

    def stats(self):
        with self._lock:
            return dict(hits=self._hits, misses=self._misses, evictions=self._evictions,
                        warm_inserts=self._warm_inserts, entries=len(self._entries), bytes=self._bytes,
                        max_bytes=self.max_bytes, max_entries=self.max_entries)


_CACHE = SnapshotCache()
register_native_caches()
CACHE_MANAGER.register('snapshot', clear_fn=_CACHE.clear, stats_fn=_CACHE.stats,
                       evict_fn=_CACHE.evict, max_bytes=_MAX_BYTES)


def _publish(snapshot, generation, *, warm=False):
    with CACHE_MANAGER.publishing(generation) as current:
        if not current:
            return snapshot
        result = _CACHE.put(snapshot, warm=warm)
        CACHE_MANAGER.touch('snapshot')
        CACHE_MANAGER.enforce_global_budget()
        return result


# Stripe only the lookup/parse/publish section. Concurrent file reads still
# verify their own bytes, and identical cold reads do not parse in parallel.
_PARSE_LOCKS = tuple(RLock() for _ in range(64))


def clear_snapshot_cache():
    CACHE_MANAGER.clear('snapshot')


def configure_snapshot_cache(max_bytes=_MAX_BYTES, max_entries=_MAX_ENTRIES):
    _CACHE.configure(max_bytes, max_entries)


def snapshot_cache_stats() -> dict:
    return _CACHE.stats()


def _validate_sidecar(path, blob, raw):
    declared = read_crs_sidecar(path, file_bytes=blob)
    try:
        document = json.loads(raw.decode('utf-8'))
    except ValueError as exc:
        raise BridgeError(f'CRS_SIDECAR_INVALID: {path.name}.crs.json') from exc
    if declared is None or document != declared[0]:
        raise BridgeError('STALE_DURING_READ: CRS sidecar changed while it was inspected')
    return declared


def warm_snapshot(path, blob, reader, sections, *, sidecar_bytes=None, crs_contract=None,
                  effective_crs=None, started_generation=None):
    """Seed a published path from its independently verified staged Reader."""
    if started_generation is None:
        started_generation = CACHE_MANAGER.generation()
    raw = sidecar_bytes if sidecar_bytes is not None else getattr(reader, '_bridge_sidecar_bytes', None)
    if raw is not None:
        # A warm hit must never circumvent the ordinary hash-bound CRS validator.
        reader = copy.copy(reader)
        reader.mapgis_crs_contract, reader.effective_crs = _validate_sidecar(Path(path), blob, raw)
        reader._bridge_sidecar_bytes = raw
        if ((crs_contract is not None and crs_contract != reader.mapgis_crs_contract) or
                (effective_crs is not None and effective_crs != reader.effective_crs)):
            raise BridgeError('CRS_SIDECAR_STALE')
    elif crs_contract is not None or getattr(reader, 'mapgis_crs_contract', None) is not None:
        raise BridgeError('CRS_SIDECAR_INVALID: missing sidecar bytes')
    return _publish(snapshot_from_parsed(path, blob, reader, sections, sidecar_bytes=raw),
                    started_generation, warm=True)


def read_snapshot(path, *, expected_sha256=None, cache: bool = True,
                  encoding_policy="strict") -> ImmutableNativeSnapshot:
    if encoding_policy not in ("strict", "gb18030"):
        raise BridgeError("ATTRIBUTE_ENCODING_POLICY: expected strict or gb18030")
    started = CACHE_MANAGER.generation()
    resolved = Path(path).resolve(strict=True)
    first = resolved.stat()
    blob = resolved.read_bytes()
    digest = sha(blob)
    side = sidecar_path(resolved)
    (_, _, side_digest), raw = _sidecar_snapshot(side)
    if expected_sha256 is not None and digest != expected_sha256:
        raise BridgeError('STALE_SOURCE: inspect the current native file first')
    key = (str(resolved), digest, side_digest, encoding_policy)
    with _PARSE_LOCKS[hash(key) % len(_PARSE_LOCKS)]:
        snapshot = _CACHE.get(key) if cache else None
        if snapshot is None:
            declared = _validate_sidecar(resolved, blob, raw) if raw is not None else None
            if encoding_policy == 'strict':
                _, reader, sections = _parse_native_bytes(blob, resolved)
            else:
                _, reader, sections = _parse_reader(blob, resolved, encoding_policy)
            if declared is not None:
                reader.mapgis_crs_contract, reader.effective_crs = declared
                reader._bridge_sidecar_bytes = raw
            snapshot = _snapshot(resolved, blob, reader, sections, raw, digest, side_digest)
            _check_source(resolved, first, blob, raw, parsed=True)
            return _publish(snapshot, started) if cache else snapshot
    CACHE_MANAGER.touch("snapshot")
    _check_source(resolved, first, blob, raw, parsed=False)
    return snapshot


def _check_source(resolved, first, blob, raw, *, parsed):
    stale = 'STALE_DURING_READ: native file changed while it was inspected'
    try:
        last = resolved.stat()
        changed = ((first.st_size, first.st_mtime_ns, first.st_ino) !=
                   (last.st_size, last.st_mtime_ns, last.st_ino))
        if len(blob) != first.st_size or ((parsed or changed) and not _same_bytes(resolved, blob)):
            raise BridgeError(stale)
    except FileNotFoundError as exc:
        raise BridgeError(stale) from exc
    if _sidecar_snapshot(sidecar_path(resolved))[1] != raw:
        raise BridgeError('STALE_DURING_READ: CRS sidecar changed while it was inspected')


def _same_bytes(path, blob):
    # Verify even same-size, same-time modifications without a second full blob.
    pos = 0
    with path.open('rb') as stream:
        while chunk := stream.read(CHUNK_SIZE):
            if not blob.startswith(chunk, pos):
                return False
            pos += len(chunk)
    return pos == len(blob)
