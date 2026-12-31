"""Reconcile owned artifacts without replaying the original native operation."""
from __future__ import annotations

import json
import math
from pathlib import Path
import uuid

import psutil

from ..artifacts import reconcile_bundle
from ..foundation import BridgeError, atomic_write_json, file_sha, sha
from ..native_backend import completed_native_child
from ..native_runtime.process import is_producer_alive


def record_producer(stage):
    owner = psutil.Process()
    atomic_write_json(stage / 'producer.json', {
        'pid': owner.pid, 'start': owner.create_time(), 'executable': owner.exe(),
    })


def require_stopped_producer(stage):
    # A corrupt marker is not evidence that the producer exited.
    try:
        owner = json.loads((stage / 'producer.json').read_bytes())
        pid, start, exe = owner['pid'], owner['start'], owner['executable']
        if (type(pid) is not int or pid <= 0 or type(start) not in (int, float)
                or not math.isfinite(start) or start <= 0 or not isinstance(exe, str) or not exe):
            raise ValueError
    except (OSError, ValueError, KeyError, TypeError, OverflowError) as exc:
        raise BridgeError('ARTIFACT_PRODUCER_IDENTITY_UNAVAILABLE') from exc
    if is_producer_alive(pid, start, executable=exe):
        raise BridgeError('ARTIFACT_PRODUCER_RUNNING')


def recover_bundle(bridge, request_id, resume, *, guard_failed=True, validate=None):
    """Adopt a sealed result first. Some producers release ownership on FAILED."""
    receipt = bridge.status(request_id)
    stage = bridge.destination_path(receipt['stage'])
    if receipt['state'] not in {'RUNNING', 'FAILED'} or (stage / 'complete.json').is_file():
        return reconcile_bundle(bridge, request_id)
    payload = receipt['payload']
    if validate is not None:
        validate(payload)
    if guard_failed or receipt['state'] == 'RUNNING':
        require_stopped_producer(stage)
    return resume(bridge, request_id, stage, payload)


def recover_native(bridge, request_id, finish, incomplete, *, log_name='native-com.json',
                   guard_failed=True, validate=None):
    def resume(bridge, request_id, stage, payload):
        # The backend checks the original child deadline, PID, desktop and final event.
        result = completed_native_child(stage / 'native', log_name)
        if result is None:
            raise BridgeError('ARTIFACT_INCOMPLETE: ' + incomplete)
        return finish(bridge, request_id, stage, payload, *result, recovered=True)

    return recover_bundle(bridge, request_id, resume, guard_failed=guard_failed, validate=validate)


def read_context(path, payload, error):
    raw = path.read_bytes()
    if sha(raw) != payload['context_sha256']:
        raise BridgeError(error)
    return json.loads(raw)


def require_sources_unchanged(sources):
    for source in sources:
        path = Path(source['file'])
        if not path.is_file() or file_sha(path) != source['sha256']:
            raise BridgeError('STALE_SOURCE')


def fresh_output_folder(bridge, stage, recovered, *, exists_error, scope_error):
    """Retain partial files as evidence and start a clean verification pass."""
    files = bridge.destination_path(stage / 'files')
    if files.parent != stage.resolve():
        raise BridgeError(scope_error)
    if files.exists():
        if not recovered:
            raise BridgeError(exists_error)
        retained = bridge.destination_path(stage / ('incomplete-files-' + uuid.uuid4().hex[:8]))
        if retained.parent != files.parent:
            raise BridgeError(scope_error)
        files.rename(retained)
    files.mkdir()
    return files
