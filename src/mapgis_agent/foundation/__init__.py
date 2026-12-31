"""Dependency-free primitives for the bridge and its file services."""
from .atomic_io import atomic_write_bytes, atomic_write_json, atomic_write_text, file_identity, fsync_file
from .cache_manager import CACHE_MANAGER, UnifiedCacheManager
from .digests import CHUNK_SIZE, file_sha, file_sha256, sha
from .exceptions import BridgeError
from .paths import destination_path, owned_path, validate_request_id
from .scalars import safe_scalar, scalar
from .serialization import compact_json_bytes, json_text, strict_json_text

__all__ = [
    "BridgeError", "CACHE_MANAGER", "CHUNK_SIZE", "UnifiedCacheManager",
    "atomic_write_bytes", "atomic_write_json", "atomic_write_text", "compact_json_bytes",
    "destination_path", "file_identity", "file_sha", "file_sha256", "fsync_file",
    "json_text", "owned_path", "safe_scalar", "scalar", "sha", "strict_json_text", "validate_request_id",
]
