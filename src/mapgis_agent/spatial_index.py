"""Persistent DBS envelope queries. All public input boxes use xmin, ymin, xmax, ymax."""
from __future__ import annotations

from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from itertools import repeat
import hashlib
import json
import math
import mmap
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Lock, RLock

import numpy as np
import shapely
from shapely import STRtree

from . import snapshot as _snapshot  # Install the legacy adapters before the owner registers.
from .foundation import CACHE_MANAGER, atomic_write_json, file_sha256


_SCHEMA = 'mapgis-agent/dbs-spatial-index/2'
_KINDS = ('wt', 'wl', 'wp')
_KIND_CODE = {kind: i for i, kind in enumerate(_KINDS)}
_OUTWARD = np.array([-np.inf, -np.inf, np.inf, np.inf], dtype=np.float32)
_RTREE_ORDER = (0, 2, 1, 3)

# Both trees use the same conservative Float32 search and exact Float64 test.
# Touching a window edge counts as an intersection, including for points.
_OVERLAP = """
    maxX >= ? AND minX <= ? AND maxY >= ? AND minY <= ?
    AND full_maxx >= ? AND full_minx <= ? AND full_maxy >= ? AND full_miny <= ?
"""
_TABLES = (
    'CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT NOT NULL)',
    """CREATE TABLE sheet_layers(
        sheet_idx INTEGER NOT NULL, sheet_id TEXT NOT NULL, kind TEXT NOT NULL,
        file_path TEXT NOT NULL, file_sha256 TEXT NOT NULL, sidecar_sha256 TEXT,
        feature_count INTEGER NOT NULL, minx REAL, miny REAL, maxx REAL, maxy REAL,
        PRIMARY KEY(sheet_idx, kind))""",
    """CREATE VIRTUAL TABLE sheet_rtree USING rtree(
        id, minX, maxX, minY, maxY,
        +full_minx REAL, +full_maxx REAL, +full_miny REAL, +full_maxy REAL)""",
    """CREATE VIRTUAL TABLE feature_rtree USING rtree(
        id, minX, maxX, minY, maxY,
        +sheet_idx INTEGER, +kind_code INTEGER, +row_idx INTEGER, +record_id INTEGER,
        +full_minx REAL, +full_maxx REAL, +full_miny REAL, +full_maxy REAL)""",
)

_trees: OrderedDict[tuple[str, str], STRtree] = OrderedDict()
_tree_lock = Lock()
_TREE_BUDGET = 48 * 1024**2
_TREE_LIMIT = 32


def _cost(tree):
    return max(1, len(tree.geometries)) * 192


def _tree_stats():
    with _tree_lock:
        return dict(entries=len(_trees), bytes=sum(map(_cost, _trees.values())))


def _evict_trees(target):
    with _tree_lock:
        while _trees and target > 0:
            target -= _cost(_trees.popitem(last=False)[1])


def _clear_trees():
    with _tree_lock:
        _trees.clear()


CACHE_MANAGER.register('spatial_index', clear_fn=_clear_trees, stats_fn=_tree_stats,
                       evict_fn=_evict_trees, max_bytes=_TREE_BUDGET)


def clear_spatial_index_cache() -> None:
    CACHE_MANAGER.clear('spatial_index')


def get_layer_strtree(path, file_sha256, geometries) -> STRtree:
    """Reuse only complete, immutable layers in dense native reader order."""
    generation = CACHE_MANAGER.generation()
    key = (os.path.abspath(path), file_sha256)
    with _tree_lock:
        tree = _trees.get(key)
        if tree is not None:
            _trees.move_to_end(key)
    if tree is not None:
        CACHE_MANAGER.touch('spatial_index')
        return tree

    tree = STRtree(geometries)
    if _cost(tree) > _TREE_BUDGET:
        return tree
    with CACHE_MANAGER.publishing(generation) as current:
        if current:
            with _tree_lock:
                tree = _trees.setdefault(key, tree)
                _trees.move_to_end(key)
                size = sum(map(_cost, _trees.values()))
                while len(_trees) > _TREE_LIMIT or size > _TREE_BUDGET:
                    size -= _cost(_trees.popitem(last=False)[1])
            CACHE_MANAGER.touch('spatial_index')
            CACHE_MANAGER.enforce_global_budget()
    return tree


def _shift(boxes, origin_x, origin_y):
    # Subtract in double precision *before* narrowing. One outward Float32
    # neighbour encloses the exact local value even if the cast rounded inwards.
    origin = (origin_x, origin_y, origin_x, origin_y)
    with np.errstate(under='ignore', over='ignore'):
        local = np.subtract(boxes, origin, dtype=np.float64).astype(np.float32)
        return np.nextafter(local, _OUTWARD)[..., _RTREE_ORDER]


def shift_bbox_to_rtree(xmin, ymin, xmax, ymax, origin_x, origin_y) -> tuple[float, float, float, float]:
    """Return outward local bounds in SQLite order (minX, maxX, minY, maxY)."""
    return tuple(_shift((xmin, ymin, xmax, ymax), origin_x, origin_y).tolist())


def _checked_box(bbox):
    xmin, ymin, xmax, ymax = map(float, bbox)
    if xmin > xmax or ymin > ymax or not all(map(math.isfinite, (xmin, ymin, xmax, ymax))):
        raise ValueError('Expected finite, ordered envelope coordinates')
    return xmin, ymin, xmax, ymax


def _box_args(bbox, origin):
    xmin, ymin, xmax, ymax = _checked_box(bbox)
    local = shift_bbox_to_rtree(xmin, ymin, xmax, ymax, *origin)
    return (*local, xmin, xmax, ymin, ymax)


def _extent(boxes):
    return (*boxes[:, :2].min(axis=0).tolist(), *boxes[:, 2:].max(axis=0).tolist())


def _collect(sheets_data):
    """Compute each layer's bounds once. Retain only the boxes and record IDs."""
    sheets, layers = [], []
    for idx, sheet in enumerate(sheets_data):
        frame = sheet.get('bbox', sheet.get('bounds'))
        extents = []
        if frame is not None:
            extents.append(_checked_box(frame))
        for kind, layer in sheet['layers'].items():
            if kind not in _KIND_CODE:
                raise ValueError(f'Unknown DBS layer kind: {kind}')
            geoms = layer.get('geometries', layer.get('geoms'))
            ids = layer.get('record_ids', layer.get('ids'))
            if geoms is None or ids is None:
                raise ValueError('A layer requires geometries and physical record IDs')
            boxes = shapely.bounds(geoms)
            if boxes.shape != (len(ids), 4) or not np.isfinite(boxes).all():
                raise ValueError('Each physical record ID requires one finite geometry envelope')
            bounds = _extent(boxes) if len(boxes) else (None,) * 4
            if len(boxes):
                extents.append(bounds)
            path = layer['file_path'] if 'file_path' in layer else layer['file']
            digest = layer['file_sha256'] if 'file_sha256' in layer else layer['expected_sha256']
            info = (idx, sheet['sheet_id'], kind, str(path), digest, layer.get('sidecar_sha256'),
                    len(boxes), *bounds)
            layers.append((info, boxes, ids))
        if not extents:
            raise ValueError('A sheet without features requires a projected extent')
        # A native layer can extend beyond the theoretical projected neatline.
        sheets.append(_extent(np.asarray(extents)))
    return sheets, layers


def _insert_features(db, origin, info, boxes, ids, first_id):
    sheet_idx, _, kind = info[:3]
    # Bound the temporary Python columns. tolist() also prevents sqlite3 from
    # binding NumPy float32 and integer scalars as blobs.
    for start in range(0, len(boxes), 8192):
        block = boxes[start:start+8192]
        stop = start + len(block)
        local = _shift(block, *origin)
        rows = zip(range(first_id+start, first_id+stop), *local.T.tolist(),
                   repeat(sheet_idx, len(block)), repeat(_KIND_CODE[kind], len(block)), range(start, stop),
                   map(int, ids[start:stop]), *block[:, _RTREE_ORDER].T.tolist(), strict=True)
        db.executemany('INSERT INTO feature_rtree VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)', rows)


def _pointer(target):
    return target.with_suffix('.ptr')


def _resolve_database(target):
    """Pointers are optional and can only name a version of the same sibling."""
    pointer = _pointer(target)
    if pointer.is_symlink() or not pointer.is_file():
        return target
    try:
        data = json.loads(pointer.read_bytes())
        name = _version_name(target, data['ledger_sha256'], data['db_sha256'])
        version = target.with_name(name)
        if (data['file'] == name and not version.is_symlink() and version.is_file()
                and file_sha256(version) == data['db_sha256']):
            return version
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return target


def _version_name(target, ledger, digest):
    if any(len(h) != 64 or any(c not in '0123456789abcdef' for c in h) for h in (ledger, digest)):
        raise ValueError('Invalid spatial index digest')
    base = target.name.removesuffix('.spatial.sqlite3')
    return f'{base}.{ledger[:12]}.{digest[:12]}.spatial.sqlite3'


def _publish_database(stage, target, digest, ledger_sha256):
    """Do not replace an open Windows database or invalidate existing readers."""
    pointer = _pointer(target)
    if not pointer.exists():
        try:
            os.replace(stage, target)
            return target
        except PermissionError:
            if target.is_symlink() or not target.is_file():
                raise
            if file_sha256(target) == digest:
                return target
    version = target.with_name(_version_name(target, ledger_sha256, digest))
    try:
        os.replace(stage, version)
    except PermissionError:
        if version.is_symlink() or not version.is_file() or file_sha256(version) != digest:
            raise
    atomic_write_json(pointer, dict(file=version.name, ledger_sha256=ledger_sha256, db_sha256=digest))
    return version


def _feature_digest(layers):
    """Hash canonical little-endian tuples in sheet, kind and dense row order.

    IDs are assigned in precisely this order. The separate image digest also
    covers the physical ID and shifted float32 bounds. Scratch space is bounded.
    """
    digest = hashlib.sha256()
    first = 1
    for info, boxes, _ in layers:
        for start in range(0, len(boxes), 8192):
            block = boxes[start:start + 8192]
            stop = start + len(block)
            records = np.empty((len(block), 8), dtype='<i8')
            records[:, 0] = np.arange(first + start, first + stop)
            records[:, 1] = info[0]
            records[:, 2] = _KIND_CODE[info[2]]
            records[:, 3] = np.arange(start, stop)
            records[:, 4:8].view('<f8')[:] = block
            digest.update(records)
        first += len(boxes)
    return digest.hexdigest()


def _aggregates(db):
    # One virtual-table scan computes both the global and per-layer triples.
    # SUM(row_idx) uses the original zero-based RTree auxiliary column.
    groups = db.execute('''SELECT sheet_idx, kind_code, COUNT(*), SUM(id), SUM(row_idx)
                           FROM feature_rtree GROUP BY sheet_idx, kind_code''')
    checks = {f'{idx}:{code}': [count, ids, rows] for idx, code, count, ids, rows in groups}
    return checks, [sum(row[i] for row in checks.values()) for i in range(3)]


def _image_digest(path, token):
    """Bind the tuple digest and SQL aggregates to every SQLite page.

    A second scan over Python tuples would dominate sparse reads. Hash the
    exact published RTree (including local bounds, parent nodes and auxiliary
    values) instead. Exclude only the fixed-width seal and the two SQLite header
    change counters updated by blobopen. The seal is the first short meta row.
    """
    marker = b'image_sha256' + token.encode('ascii')
    with path.open('rb') as stream, mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_READ) as data:
        pos = data.find(marker)
        if pos < 100 or len(token) != 64:
            raise ValueError('Missing spatial image digest')
        pos += len(b'image_sha256')
        digest = hashlib.sha256()
        with memoryview(data) as buf:
            digest.update(buf[:24])
            digest.update(buf[28:92])
            digest.update(buf[96:pos])
            digest.update(buf[pos + 64:])
        return digest.hexdigest()


def _seal_database(db, stage):
    # Use SQLite's in-place blob API so the record cannot move or resize.
    digest = _image_digest(stage, '0' * 64)
    rowid, = db.execute("SELECT rowid FROM meta WHERE key='image_sha256'").fetchone()
    with db.blobopen('meta', 'value', rowid) as value:
        value.write(digest.encode('ascii'))


def _verified_groups(path, meta):
    # RTree auxiliary columns live in the rowid shadow table in declaration
    # order. One sequential scan avoids a second set of random lookups through
    # the virtual table. Compare against groups built from the virtual rows.
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
        db.execute('PRAGMA temp_store=MEMORY')
        rows = db.execute('''SELECT a0, a1, COUNT(*), SUM(rowid), SUM(a2)
                             FROM feature_rtree_rowid GROUP BY a0, a1''')
        checks = {f'{idx}:{code}': [count, ids, indices] for idx, code, count, ids, indices in rows}
    counts = json.loads(meta['per_sheet_kind_counts'])
    return (checks == json.loads(meta['per_sheet_kind_checksums'])
            and {k: v[0] for k, v in checks.items()} == {k: n for k, n in counts.items() if n})


def _verified_totals(db, meta):
    count, ids, rows = db.execute('SELECT COUNT(*), SUM(id), SUM(row_idx) FROM feature_rtree').fetchone()
    return (count == int(meta['total_feature_count']) == int(meta['feature_count'])
            and [count, ids or 0, rows or 0] == json.loads(meta['feature_checksums']))


class TwoLevelSpatialIndex:
    """A read-only snapshot. Calls on one handle are serialized, including close."""

    @staticmethod
    def build(db_path, library_id, ledger_sha256, sheets_data, *, crs_wkt=None) -> dict:
        """Atomically publish the spatial companion of an immutable JSON ledger.

        Each sheet has sheet_id, bbox and layers keyed by wt/wl/wp. Each layer
        supplies file_path, file_sha256, optional sidecar_sha256, geometries and
        record_ids in reader order. Ledger keys file/expected_sha256 also work.
        Sheet and row indices are zero-based. Physical record IDs can have gaps.
        """
        sheets, layers = _collect(sheets_data)
        layers.sort(key=lambda layer: (layer[0][0], _KIND_CODE[layer[0][2]]))
        xmin, ymin, xmax, ymax = _extent(np.asarray(sheets)) if sheets else (0.,) * 4
        origin = (xmin/2 + xmax/2, ymin/2 + ymax/2)
        count = sum(len(boxes) for _, boxes, _ in layers)
        counts = {f'{info[0]}:{_KIND_CODE[info[2]]}': len(boxes) for info, boxes, _ in layers}
        meta = {'image_sha256': '0' * 64, 'schema': _SCHEMA, 'library_id': library_id, 'ledger_sha256': ledger_sha256,
                'origin_x': repr(origin[0]), 'origin_y': repr(origin[1]), 'crs_wkt': crs_wkt or '',
                'sheet_count': str(len(sheets)), 'feature_count': str(count),
                'total_feature_count': str(count), 'feature_content_sha256': _feature_digest(layers),
                'per_sheet_kind_counts': json.dumps(counts, sort_keys=True)}
        path = Path(db_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(prefix='.spatial-', dir=path.parent) as temp:
            stage = Path(temp)/path.name
            with closing(sqlite3.connect(stage)) as db, db:
                db.execute('PRAGMA temp_store=MEMORY')
                db.execute('BEGIN')
                for statement in _TABLES:
                    db.execute(statement)
                db.executemany('INSERT INTO meta VALUES (?,?)', meta.items())
                db.executemany('INSERT INTO sheet_layers VALUES (?,?,?,?,?,?,?,?,?,?,?)',
                               (info for info, _, _ in layers))
                db.executemany('INSERT INTO sheet_rtree VALUES (?,?,?,?,?,?,?,?,?)',
                               ((idx, *_box_args(bounds, origin)) for idx, bounds in enumerate(sheets)))
                first_id = 1
                for info, boxes, ids in layers:
                    _insert_features(db, origin, info, boxes, ids, first_id)
                    first_id += len(boxes)
                checks, totals = _aggregates(db)
                if {k: v[0] for k, v in checks.items()} != {k: n for k, n in counts.items() if n}:
                    raise ValueError('Spatial index row count mismatch')
                db.execute('INSERT INTO meta VALUES (?,?)', ('feature_checksums', json.dumps(totals)))
                db.execute('INSERT INTO meta VALUES (?,?)', ('per_sheet_kind_checksums', json.dumps(checks)))
                db.commit()
                _seal_database(db, stage)
            with stage.open('r+b') as stream:
                os.fsync(stream.fileno())
            digest = file_sha256(stage)
            path = _publish_database(stage, path, digest, ledger_sha256)
        return {'index_db': str(path), 'origin': origin, 'sheet_count': len(sheets),
                'feature_count': count, 'db_sha256': digest}

    def __init__(self, db_path):
        self._lock = RLock()
        self._sealed = False
        self.path = _resolve_database(Path(db_path).absolute())
        uri = self.path.as_uri() + '?mode=ro'
        self._db = sqlite3.connect(uri, uri=True, check_same_thread=False)
        try:
            self._db.execute('PRAGMA mmap_size=134217728')
            self._meta = dict(self._db.execute('SELECT key, value FROM meta'))
            self.origin = (float(self._meta['origin_x']), float(self._meta['origin_y']))
            if not all(map(math.isfinite, self.origin)):
                raise ValueError('Invalid spatial index origin')
        except BaseException:
            self.close()
            raise

    @classmethod
    def open(cls, db_path) -> TwoLevelSpatialIndex:
        return cls(db_path)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def close(self):
        with self._lock:
            self._db.close()

    @contextmanager
    def read_transaction(self):
        """Keep verification and the subsequent window query on one snapshot."""
        with self._lock:
            self._db.execute('BEGIN')
            try:
                yield self
            finally:
                self._sealed = False
                self._db.rollback()

    def verify_image(self, library_id, ledger_sha256):
        """Verify exact SQLite content before allowing read-only sparse prefetch.

        Reuse this proof only inside the same pinned SQLite read transaction.
        Publication still requires all independent logical checks in verify_ledger.
        """
        with self._lock:
            meta = self._meta
            if (meta.get('schema') != _SCHEMA or meta.get('library_id') != library_id
                    or meta.get('ledger_sha256') != ledger_sha256):
                return False
            if self._sealed and self._db.in_transaction:
                return True
            if (dict(self._db.execute('SELECT key, value FROM meta')) != meta
                    or self.path.with_name(self.path.name + '-wal').exists()):
                return False
            if _image_digest(self.path, meta['image_sha256']) != meta['image_sha256']:
                return False
            self._sealed = self._db.in_transaction
            return True

    def verify_ledger(self, library_id, ledger_sha256) -> bool:
        with self._lock:
            try:
                if not self.verify_image(library_id, ledger_sha256):
                    return False
                meta = self._meta
                if self._db.execute('SELECT COUNT(*) FROM sheet_rtree').fetchone()[0] != int(meta['sheet_count']):
                    return False
                if int(meta['total_feature_count']) < 8192:
                    return _verified_totals(self._db, meta) and _verified_groups(self.path, meta)
                with ThreadPoolExecutor(max_workers=1) as pool:
                    groups = pool.submit(_verified_groups, self.path, meta)
                    return _verified_totals(self._db, meta) and groups.result()
            except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, AttributeError):
                return False

    def layer_counts(self):
        counts = json.loads(self._meta['per_sheet_kind_counts'])
        return {(int(idx), _KINDS[int(code)]): n for key, n in counts.items()
                for idx, code in [key.split(':')]}

    def _sheet_ids(self, args):
        rows = self._db.execute(f'SELECT id FROM sheet_rtree WHERE {_OVERLAP} ORDER BY id', args)
        return [row[0] for row in rows]

    def query_sheets(self, bbox) -> list[int]:
        with self._lock:
            return self._sheet_ids(_box_args(bbox, self.origin))

    def _records(self, bbox, kind, sheet_indices):
        if kind is not None and kind not in _KIND_CODE:
            raise ValueError(f'Unknown DBS layer kind: {kind}')
        with self._lock:
            args = list(_box_args(bbox, self.origin))
            hits = self._sheet_ids(args) if sheet_indices is None else sheet_indices
            if not hits:
                return
            sql = f'SELECT sheet_idx, kind_code, row_idx, record_id FROM feature_rtree WHERE {_OVERLAP}'
            if kind is not None:
                sql += ' AND kind_code = ?'
                args.append(_KIND_CODE[kind])
            # Avoid exceeding SQLite's bind variable limit on very large mosaics.
            if len(hits) + len(args) <= self._db.getlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER):
                sql += ' AND sheet_idx IN (' + ','.join('?' for _ in hits) + ')'
                args.extend(map(int, hits))
                allowed = None
            else:
                allowed = set(hits)
            sql += ' ORDER BY sheet_idx, kind_code, row_idx'
            for sheet, code, row, record in self._db.execute(sql, args):
                if allowed is None or sheet in allowed:
                    yield sheet, _KINDS[code], row, record

    def query_records(self, bbox, *, kind: str | None = None) -> list[tuple[int, str, int, int]]:
        """Return exact envelope hits in sheet, WT/WL/WP and native row order."""
        return list(self._records(bbox, kind, None))

    def query_features(self, bbox, *, kind: str | None = None,
                       sheet_indices: list[int] | None = None) -> dict[tuple[int, str], list[int]]:
        """Group candidate rows, optionally reusing the first-level query result."""
        groups = {}
        for sheet, layer, row, _ in self._records(bbox, kind, sheet_indices):
            groups.setdefault((sheet, layer), []).append(row)
        return groups
