"""Exact envelope candidates, selective native decoding and dense fallback."""
from concurrent.futures import ThreadPoolExecutor
import json
import math
from pathlib import Path
import sqlite3

import numpy as np
import shapely
from shapely.geometry import box

from ..foundation import BridgeError, sha
from ..spatial_index import TwoLevelSpatialIndex, get_layer_strtree
from .layers import _KINDS, _load, _owned, _read_layer, _require_fresh
from .library import _library_path
from .output import _publish, _write_layer


class _Candidates(dict):
    def __init__(self, rows, counts):
        super().__init__(rows)
        self.counts = counts
        self.pending = {}

    def sparse(self, key):
        return len(self[key]) <= .75 * self.counts[key]

    def prefetch(self, pool, sheets, read_layer):
        # Only materialize sparse rows from the hash-verified image. Bound
        # speculative work to one batch, even for a very large mosaic.
        for key, rows in self.items():
            idx, kind = key
            if self.counts[key] >= 8192 and self.sparse(key):
                binding = sheets[idx]['layers'][kind]
                self.pending[key] = pool.submit(read_layer, kind, binding, rows=rows)
                if len(self.pending) == 6:
                    break


def _window_candidates(path, library_id, digest, bbox, sheets=None, read_layer=_read_layer):
    """None requests a full scan. Only a verified companion can certify an empty hit."""
    try:
        with TwoLevelSpatialIndex.open(path) as spatial, spatial.read_transaction():
            if not spatial.verify_image(library_id, digest):
                return None
            hits = spatial.query_sheets(bbox)
            candidates = _Candidates(spatial.query_features(bbox, sheet_indices=hits), spatial.layer_counts())
            # Overlap the independent SQL scans with read-only parsing. No
            # result, including an empty hit, escapes before verification.
            with ThreadPoolExecutor(max_workers=6) as pool:
                if sheets:
                    candidates.prefetch(pool, sheets, read_layer)
                if spatial.verify_ledger(library_id, digest):
                    return candidates
    except (OSError, sqlite3.Error, KeyError, ValueError, IndexError, TypeError, AttributeError):
        # Reject damaged indexes without swallowing native decoding or binding errors.
        return None
    return None


def _parts(layer, rows, window):
    # Avoid overlay for complete features. Retain exact overlay semantics on
    # the boundary, dropping lower-dimensional contacts and exploding pieces.
    geoms = np.asarray(layer.reader.geom, dtype=object)[rows]
    bounds = shapely.bounds(geoms)
    x0, y0, x1, y1 = window.bounds
    inside = ((bounds[:, 0] >= x0) & (bounds[:, 1] >= y0)
              & (bounds[:, 2] <= x1) & (bounds[:, 3] <= y1))
    geoms[~inside] = shapely.intersection(geoms[~inside], window)
    wanted = {'POINT': 0, 'LINE': 1, 'POLYGON': 3}[layer.reader.shapeType]
    types = shapely.get_type_id(geoms)
    if (types == wanted).all() and not shapely.is_empty(geoms).any():
        yield from zip(rows, geoms)
        return
    for row, geom in zip(rows, geoms):
        todo = [geom]
        while todo:
            piece = todo.pop()
            if piece.is_empty:
                continue
            if shapely.get_type_id(piece) == wanted:
                yield row, piece
            elif hasattr(piece, 'geoms'):
                todo.extend(reversed(piece.geoms))


def _window_parts(sheets, candidates, loaded, kind, window, read_layer=_read_layer):
    def select(idx):
        sheet = sheets[idx]
        if candidates is None:
            layer = loaded[idx].layers[kind]
            tree = get_layer_strtree(layer.path, layer.digest, layer.reader.geom)
            return layer, np.sort(tree.query(window)).tolist()
        rows = candidates[idx, kind]
        binding = sheet['layers'][kind]
        if candidates.sparse((idx, kind)):
            pending = candidates.pending.pop((idx, kind), None)
            layer = pending.result() if pending else read_layer(kind, binding, rows=rows)
            return layer, range(len(rows))
        return read_layer(kind, binding), rows

    indices = [i for i in range(len(sheets)) if candidates is None or candidates.get((i, kind))]
    if not indices:
        return
    for idx in indices:
        layer, rows = select(idx)
        for row, geometry in _parts(layer, rows, window):
            yield sheets[idx]['sheet_id'], layer, row, geometry


def export_multisheet_window(root, library_id, bbox, output_dir, *, read_layer=_read_layer):
    """Clip in the ledger CRS and combine records into one native output per nonempty type."""
    if (not isinstance(bbox, (list, tuple)) or len(bbox) != 4
            or any(type(v) not in (int, float) or not math.isfinite(v) for v in bbox)
            or bbox[0] >= bbox[2] or bbox[1] >= bbox[3]):
        raise BridgeError('DBS_WINDOW: provide finite [xmin, ymin, xmax, ymax]')
    root = Path(root).resolve()
    index = _library_path(root, library_id)
    raw = index.read_bytes()
    ledger = json.loads(raw)
    if ledger.get('schema') != 'mapgis-agent/dbs-library/1' or ledger['library_id'] != library_id:
        raise BridgeError('DBS_INDEX: incompatible library ledger')
    sheets = [{'sheet_id': sheet['sheet_id'], 'layers': sheet['layers']} for sheet in ledger['sheets']]
    digest = sha(raw)
    output = _owned(root, output_dir)
    window = box(*bbox)
    # A legacy receipt might certify a partial index hit or stale area fields.
    # Do not silently replay it as a verified export of the same window.
    payload = {'schema': 'mapgis-agent/dbs-window/2', 'library_id': library_id,
               'index_sha256': digest, 'bbox': list(bbox), 'crs': ledger['crs']}

    def render(stages):
        candidates = _window_candidates(index.with_suffix('.spatial.sqlite3'), library_id, digest, bbox,
                                        sheets, read_layer)
        loaded = _load(sheets, read_layer)[0] if candidates is None else None
        counts, mapping, source_rows = {}, {}, {}
        for kind in _KINDS:
            selected = list(_window_parts(sheets, candidates, loaded, kind, window, read_layer))
            counts[kind] = len(selected)
            if selected:
                source_rows[kind] = [layer.source_row(row) for _, layer, row, _ in selected]
                mapping[kind] = _write_layer(stages/('window.'+kind), kind, selected, ledger['scale'])
        if index.read_bytes() != raw:
            raise BridgeError('STALE_SOURCE: DBS library changed during export')
        return {**payload, 'record_counts': counts, 'lineage': mapping, 'source_row_indices': source_rows}

    # _publish checks all bindings before any decode and again before rename.
    # Recheck on return as well, including the existing-receipt path.
    result = _publish(output, sheets, payload, render)
    _require_fresh(sheets)
    if index.read_bytes() != raw:
        raise BridgeError('STALE_SOURCE: DBS library changed during export')
    return result
