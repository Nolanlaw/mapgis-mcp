"""Deterministic JSON responses and project-local, digest-bound large results."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import tempfile
from threading import Lock
from typing import Any

from .transport.primitives import bridge_error, sha


_LIST_KEYS = ('collection.features', 'rows', 'violations', 'jobs', 'steps')
_publish_lock = Lock()


def compact_json_bytes(payload: Any) -> bytes:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(',', ':'),
                      allow_nan=False).encode('utf-8')


def _target(root: str | Path, digest: str) -> Path:
    if not isinstance(digest, str) or not re.fullmatch(r'[0-9a-f]{64}', digest):
        raise bridge_error('INVALID_TOOL_ARGUMENTS: expected a lowercase SHA-256 digest')
    target = Path(root).resolve() / 'work' / 'mcp-payloads' / f'{digest}.json'
    # Check directory junctions as well as the file, before reading or creating anything.
    for path in (target.parent.parent, target.parent, target):
        # On Windows a non-strict resolve racing the first rename can expose a
        # transient extended-length prefix. Only resolve existing path components.
        if os.path.lexists(path) and (path.is_symlink() or path.is_junction() or path.resolve(strict=True) != path):
            raise bridge_error('ARTIFACT_OBJECT_PATH: payload must stay in the project store')
    if os.path.lexists(target) and (not target.is_file() or target.stat().st_nlink != 1):
        raise bridge_error('ARTIFACT_OBJECT_PATH: expected a regular payload file')
    return target


def _list_field(payload, key):
    if key is None and isinstance(payload, list):
        return None, payload
    for name in _LIST_KEYS if key is None else (key,):
        value = payload
        for part in name.split('.'):
            if not isinstance(value, dict) or part not in value:
                break
            value = value[part]
        else:
            if isinstance(value, list):
                return name, value
    if key is not None:
        raise bridge_error('INVALID_TOOL_ARGUMENTS: key must identify a list')
    return None, None


def _auto_summary(payload: Any) -> dict:
    summary = {}
    if isinstance(payload, dict):
        for key in ('count', 'returned', 'next_offset', 'step_count', 'succeeded', 'parallel'):
            if key in payload and (payload[key] is None or isinstance(payload[key], int)):
                summary[key] = payload[key]
    key, rows = _list_field(payload, None)
    if rows is not None:
        summary.update(key=key, total=len(rows))
    return summary or {'type': type(payload).__name__}


def _spill(root, payload, raw, kind, summary):
    from .object_store import file_sha256

    digest = sha(raw)
    with _publish_lock:
        target = _target(root, digest)
        target.parent.mkdir(parents=True, exist_ok=True)
        if not (target.is_file() and target.stat().st_size == len(raw) and file_sha256(target) == digest):
            fd, name = tempfile.mkstemp(dir=target.parent, prefix='.payload-', suffix='.tmp')
            try:
                with os.fdopen(fd, 'wb') as stream:
                    stream.write(raw)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(name, target)
            finally:
                Path(name).unlink(missing_ok=True)
    return {
        'offloaded': True,
        'resource_link': {'type': 'resource_link', 'uri': target.as_uri(), 'path': str(target),
                          'sha256': digest, 'mimeType': 'application/json', 'bytes': len(raw), 'kind': kind},
        'summary': summary or _auto_summary(payload),
        'read_via': {'tool': 'mapgis_run_plan', 'action': 'batch',
                     'arguments': {'read_spill': {'sha256': digest, 'offset': 0, 'limit': 20}}},
    }


def spill_payload(root: str | Path, payload: Any, *, kind: str = 'tool_result',
                  summary: dict | None = None) -> dict:
    return _spill(root, payload, compact_json_bytes(payload), kind, summary)


def maybe_spill(root: str | Path, payload: dict, *, threshold_bytes: int | None,
                kind: str = 'tool_result', summary: dict | None = None) -> dict:
    if type(threshold_bytes) is not int or threshold_bytes <= 0:
        return payload
    raw = compact_json_bytes(payload)
    if len(raw) <= threshold_bytes:
        return payload
    return _spill(root, payload, raw, kind, summary)


def read_spilled_payload(root: str | Path, digest: str, *, offset: int = 0, limit: int = 20,
                         key: str | None = None) -> dict:
    """Page a list, a single small value, or text chunks of a large unstructured JSON value."""
    if (type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 100
            or (key is not None and (not isinstance(key, str) or not key))):
        raise bridge_error('INVALID_TOOL_ARGUMENTS: expected offset >= 0, limit 1..100 and an optional key')
    raw = _target(root, digest).read_bytes()
    if sha(raw) != digest:
        raise bridge_error('PAYLOAD_CORRUPT')
    try:
        payload = json.loads(raw)
    except ValueError as exc:
        raise bridge_error('PAYLOAD_CORRUPT') from exc
    name, rows = _list_field(payload, key)
    page = {'sha256': digest, 'offset': offset, 'key': name}
    if rows is not None:
        total = len(rows)
        items = rows[offset:offset + limit]
    elif len(raw) <= 16_384:
        total = 1
        items = [payload] if offset == 0 else []
    else:
        text = raw.decode('utf-8')
        size = 4096
        total = (len(text) + size - 1) // size
        page['format'] = 'json_chunks'
        items = [text[i * size:(i + 1) * size] for i in range(offset, min(total, offset + limit))]
    end = offset + len(items)
    return page | {'items': items, 'total': total, 'returned': len(items),
                   'next_offset': end if end < total else None}
