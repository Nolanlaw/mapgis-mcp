"""Compatibility surface for hash-bound DBS sheet libraries."""
from .dbs.layers import Layer, Sheet, _load, _read_layer, _require_fresh, validate_multisheet_schema
from .dbs.library import _library_path, build_multisheet_library
from .dbs.output import _write_layer
from .dbs.seams import Contact, edge_match_sheets
from .dbs.window import _window_candidates, _window_parts, export_multisheet_window as _export
from .spatial_index import TwoLevelSpatialIndex, get_layer_strtree


def export_multisheet_window(root, library_id, bbox, output_dir):
    """Clip saved layers in the ledger CRS, preserving their physical record lineage."""
    return _export(root, library_id, bbox, output_dir, read_layer=_read_layer)
