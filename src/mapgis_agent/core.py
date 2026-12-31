"""Compatibility surface for MapGIS saved-file inspection and transactions."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from pymapgis import Reader, reader as native

from .attribute_codec import read_header as _attribute_header
from .engine.patch import PatchEngine, pack_number, style_location
from .engine.recovery import RecoveryEngine
from .foundation import BridgeError, CHUNK_SIZE, file_sha256, scalar, sha, strict_json_text as json_text
from .io.crs_sidecar import _sidecar_snapshot
from .io.native import (
    _filter_deleted_rows, _section_entries, annotation_text, layout_signature,
    native_ids, require_native_crs, stale_attribute_headers,
)
from .ledger.sqlite_ledger import (
    SQLiteLedger, _database_init_lock, _initialized_databases, ensure_ledger_db,
)
from .services.inspection import InspectionService
from .services.publication import PublicationService
from .snapshot import _parse_native_bytes, clear_native_cache, read_native

_layout_signature = layout_signature


class Bridge(InspectionService, PatchEngine, PublicationService, RecoveryEngine, SQLiteLedger):
    """Project-local branches. Physical slots are independent of an attribute called ID."""

    @staticmethod
    def _parse_candidate(blob: bytes, path: Path):
        return _parse_native_bytes(blob, path)
