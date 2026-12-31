"""Public vector exchange and SQL query API."""

from .exchange_io import query as _query
from .exchange_io.export import export_vector, prepare_export
from .exchange_io.ingest import prepare_import
from .exchange_io.query import clear_attribute_query_cache
from .exchange_io.source import vector_source_info

# Wave 1's native cache adapter locates these two handles on this module.
_QUERY_CACHE = _query._QUERY_CACHE
_QUERY_LOCK = _query._QUERY_LOCK
_build_query_index = _query._build_query_index

__all__ = [
    "clear_attribute_query_cache",
    "export_vector",
    "prepare_export",
    "prepare_import",
    "query_attributes",
    "vector_source_info",
]


def query_attributes(file: str, expected_sha256: str, sql: str, limit: int = 1000) -> dict:
    """Run a bounded read-only statement against the hash-bound native attributes."""
    return _query.query_attributes(file, expected_sha256, sql, limit, build=_build_query_index)
