"""Path and JSON conventions shared by MapPlan and its checkpoint readers."""
import json
from pathlib import Path

from ..foundation import BridgeError, atomic_write_text, sha, strict_json_text, validate_request_id


def _write_json(path, value):
    atomic_write_text(path, strict_json_text(value))


def _digest(data):
    return sha(strict_json_text(data).encode('utf-8'))


def _read_json(path, default=None):
    return json.loads(path.read_text(encoding='utf-8')) if path.is_file() else default


def plan_folder(directory, plan_id):
    validate_request_id(plan_id.replace('.', '_'))
    if plan_id.upper() == 'OBJECTS':
        raise BridgeError('PLAN_ID: objects is reserved')
    folder = directory / plan_id
    if folder.resolve() != folder:
        raise BridgeError('PLAN_PATH: state must remain within the project')
    return folder


def _basename(name):
    if (not isinstance(name, str) or Path(name).name != name or any(c in name for c in '\\/:')
            or name in ('', '.', '..') or name.rstrip(' .') != name):
        raise BridgeError('PLAN_OUTPUT_NAME: use a single portable basename')
    return name


def _members(obj):
    yield obj
    if 'sidecar' in obj:
        yield obj['sidecar']
