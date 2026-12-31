"""Publish a spatial companion only after claiming the immutable DBS ledger."""
import os
from pathlib import Path
from tempfile import TemporaryDirectory

from ..foundation import BridgeError, json_text, sha, validate_request_id
from ..spatial_index import TwoLevelSpatialIndex, _publish_database
from .layers import _describe, _load, _owned, _require_fresh, _tolerance
from .seams import _measure


def _library_path(root, library_id):
    return _owned(root, f'work/dbs/libraries/{validate_request_id(library_id)}.json')


def build_multisheet_library(root, library_id, sheets, *, tolerance=0., key_fields=()):
    """Persist the sheet hashes, bounds, CRS contract and reports for all adjacent pairs."""
    root = Path(root).resolve()
    path = _library_path(root, library_id)
    tolerance = _tolerance(tolerance)
    loaded, pairs = _load(sheets)
    report = {'schema': 'mapgis-agent/dbs-library/1', 'library_id': library_id,
              **_describe(loaded, pairs), 'seams': [_measure(*pair, None, tolerance, key_fields, False)[0] for pair in pairs]}
    content = json_text(report).encode('utf-8')
    digest = sha(content)
    spatial = path.with_suffix('.spatial.sqlite3')
    _require_fresh(loaded)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists() and path.read_bytes() != content:
        raise BridgeError('OUTPUT_CONFLICT: this library ID already binds different content')
    data = [{'sheet_id': sheet.code, 'bbox': sheet.bounds,
             'layers': {kind: {**layer.binding(), 'geometries': layer.reader.geom, 'record_ids': layer.ids}
                        for kind, layer in sheet.layers.items()}} for sheet in loaded]
    with TemporaryDirectory(prefix='index-', dir=path.parent) as temp:
        stage = Path(temp)/path.name
        staged_db = Path(temp)/spatial.name
        with stage.open('wb') as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        summary = TwoLevelSpatialIndex.build(staged_db, library_id, digest, data, crs_wkt=report['crs']['wkt'])
        _require_fresh(loaded)
        # Claim the immutable ledger first. A competing build with different
        # content must never replace the winning ledger's spatial companion.
        try:
            os.link(stage, path)
        except FileExistsError:
            if path.read_bytes() != content:
                raise BridgeError('OUTPUT_CONFLICT: this library ID already binds different content')
        spatial = _publish_database(staged_db, spatial, summary['db_sha256'], digest)
    return {**report, 'index': str(path), 'index_sha256': digest, 'spatial_index': str(spatial)}
