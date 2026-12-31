"""Exact-build native file calls in an owned, isolated legacy x86 process.

No desktop interaction, editor injection or arbitrary native function tool.
Candidates go through the existing Bridge ledger and explicit apply operation.
"""
from __future__ import annotations

from contextvars import ContextVar
from importlib import import_module
from inspect import signature
import json
import io
import math
import os
from pathlib import Path
import struct
import subprocess
import tempfile
import time
import uuid

import psutil

from .comparison import compare_native_files
from .foundation import BridgeError, sha, strict_json_text as json_text
from .io.native import layout_signature, native_ids, stale_attribute_headers
from .ledger.requests import RequestLedger as Bridge
from .snapshot import read_native
from .native_state import PROFILE
from .topology import validate_wp_topology, _wp_arc_records, _wp_nodes
from .desktop import PrivateDesktop
from .native_paths import NativePathAlias
from .native_runtime import license as licensing
from .native_runtime.identity import (binary_profile as _binary_profile, file_version as _file_version,
                                      worker_digest as _worker_digest)
from .native_runtime.job_guard import (guard_owned_process as _guard_owned_process, owned_process,
                                       stop_owned_process as _stop_owned_process)
from .native_runtime.process import (child_failure, durable_write, flush_file, is_producer_alive,
                                     matching_process, process_start_time, read_child_receipt, read_events)

# Optional high-level services are resolved only by their calling entry points.
# None is needed while importing the backend or starting an isolated child.
_EXTENSIONS = {'pools': '.worker_pool', 'append': '.native_append', 'plot': '.native_plot'}


def _extension(name):
    return import_module(_EXTENSIONS[name], __package__)


KINDS = {'LINE': 0, 'POINT': 1, 'POLYGON': 2}


def _native_opcode(operation: str) -> str:
    return {'line.smooth':'line.replace', 'arc.smooth':'arc.replace', 'line.resize':'line.replace', 'line.extend_to':'line.replace'}.get(operation,operation)


def _resolve_license_server_config(root: Path, config: dict) -> tuple[Path | None, bool]:
    """Resolve optional user-configured local MapGIS license server executable."""
    exe_raw = config.get('license_server_executable')
    auto_start = config.get('auto_start_license_server')
    if exe_raw is None and auto_start is None:
        repo_cfg_file = Path(__file__).resolve().parents[2] / 'config.local.json'
        if repo_cfg_file.is_file() and repo_cfg_file.resolve() != (root / 'config.local.json').resolve():
            try:
                repo_cfg = json.loads(repo_cfg_file.read_text(encoding='utf8'))
                req_install = config.get('mapgis_installation')
                repo_install = repo_cfg.get('mapgis_installation')
                if req_install and repo_install and Path(req_install).resolve() == Path(repo_install).resolve():
                    exe_raw = repo_cfg.get('license_server_executable')
                    auto_start = repo_cfg.get('auto_start_license_server')
            except Exception:
                return None, False
    if auto_start is not True or not exe_raw:
        return None, False
    return Path(str(exe_raw)), True


_find_running_license_server = licensing.find_running_license_server
_license_pids = licensing._license_pids
# Legacy launchers pass strings to _run_child and have no root argument. Keep
# the validated project binding local to this call context, never infer a
# licence executable by searching ancestors of an arbitrary staging folder.
_child_profile = ContextVar('mapgis_child_profile', default=None)


def _license_pid(exe_path: Path) -> int | None:
    return licensing.license_pid(exe_path, find=_find_running_license_server)


def probe_license_server(config: dict) -> dict:
    return licensing.probe_license_server(config, find=_find_running_license_server)


def ensure_license_server(root: Path, config: dict | None = None, *, wait_seconds: float = 3.0) -> dict:
    """Compatibility entry point. Resolve project opt-in before delegating to the runtime."""
    if config is None:
        config_file = root / 'config.local.json'
        config = json.loads(config_file.read_bytes()) if config_file.exists() else {}
    path, enabled = _resolve_license_server_config(root, config)
    settings = {'license_server_executable': str(path) if path else None, 'auto_start_license_server': enabled}
    return licensing.ensure_license_server(settings, wait_seconds=wait_seconds,
                                           find=_find_running_license_server, popen=subprocess.Popen)


def _execution_configuration(root: Path, configure=None) -> tuple[Path, Path]:
    """Explicit execution opt-in, retaining legacy one-argument configuration hooks."""
    if configure is None:
        configure = backend_configuration
    try:
        signature(configure).bind(root, start_license_server=True)
    except TypeError:
        return configure(root)
    return configure(root, start_license_server=True)


def _require_license(root, config):
    status = ensure_license_server(root, config)
    if status['configured'] and not status['running']:
        raise BridgeError(status.get('error') or 'LICENSE_SERVER_UNAVAILABLE: check 127.0.0.1:10001')


def _license_for_child(args, folder):
    profile = _child_profile.get()
    if profile is None or len(args) < 3:
        return
    root, executable, dll, config_digest = profile
    if (Path(args[0]) != executable or Path(args[2]) != dll
            or not folder.resolve().is_relative_to(root / 'work')):
        return
    raw = (root / 'config.local.json').read_bytes()
    if sha(raw) != config_digest:
        raise BridgeError('NATIVE_CONFIGURATION_CHANGED: revalidate the project before launch')
    _require_license(root, json.loads(raw))


def backend_configuration(root: Path, *, start_license_server: bool = False) -> tuple[Path, Path]:
    _child_profile.set(None)
    config_file = root / 'config.local.json'
    raw = config_file.read_bytes() if config_file.exists() else b'{}'
    config = json.loads(raw)
    if config.get('native_backend_legacy_dep_compatibility') is not True:
        raise BridgeError('LEGACY_HOST_DISABLED: enable only the isolated x86 host after accepting its legacy DEP compatibility; no system setting change is needed')
    if not config.get('mapgis_installation'):
        raise BridgeError('NATIVE_INSTALLATION_MISSING: configure the existing licensed MapGIS installation')
    dll = Path(config['mapgis_installation']).resolve() / 'program' / 'bas60.dll'
    dll_error = 'NATIVE_BUILD_MISMATCH: this backend requires the verified BAS60 build'
    try:
        digest, machine, _ = _binary_profile(*_file_version(dll))
    except FileNotFoundError as exc:
        raise BridgeError(dll_error) from exc
    if digest != PROFILE['bas60.dll'] or machine != 0x14c:
        raise BridgeError(dll_error)
    directory = Path(__file__).resolve().parent / 'bin'
    executable = directory / 'MapgisNativeWorker.exe'
    expected = _worker_digest(*_file_version(directory / 'native-worker.json'))
    worker_error = 'NATIVE_WORKER_MISMATCH: rebuild or restore the packaged worker'
    try:
        digest, machine, flags = _binary_profile(*_file_version(executable))
    except FileNotFoundError as exc:
        raise BridgeError(worker_error) from exc
    if digest != expected:
        raise BridgeError(worker_error)
    if machine != 0x14c or flags & 0x100:
        raise BridgeError('NATIVE_WORKER_PROFILE: expected isolated x86 legacy host')
    if start_license_server is True:
        _require_license(root, config)
    _child_profile.set((root.resolve(), executable, dll, sha(raw)))
    return executable, dll


def _run_child(args: list[str], folder: Path, log_name: str, *, mfc_windows: bool = False,
               guard_process: bool = True) -> tuple[dict, list[dict]]:
    """All children are guarded. The legacy guard_process argument is retained for callers."""
    _license_for_child(args, folder)
    stdout_file, stderr_file = folder / (log_name + '.stdout'), folder / (log_name + '.stderr')
    with (stdout_file.open('xb') as out, stderr_file.open('xb') as err,
          PrivateDesktop(mfc_windows=mfc_windows) as desktop,
          owned_process(args, popen=subprocess.Popen, error_type=BridgeError, cwd=folder, stdout=out, stderr=err,
                        creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
                        startupinfo=desktop.startupinfo, env=desktop.environment) as process):
        try:
            created = process_start_time(process)
        except (OSError, psutil.Error) as exc:
            raise BridgeError('NATIVE_PROCESS_IDENTITY: cannot persist child creation time') from exc
        identity = {'pid': process.pid, 'desktop': desktop.name, 'job_guarded': process.job_guarded,
                    'job_guard_status': process.job_guard_status}
        started = {**identity, 'process_start': created, 'executable': str(Path(args[0]).resolve()),
                   'stdout': str(stdout_file), 'stderr': str(stderr_file)}
        durable_write(folder / (log_name + '.started.json'), json_text(started).encode('utf8'))
        timed_out = False
        try:
            process.wait(timeout=30)
        except subprocess.TimeoutExpired:
            timed_out = True
            _stop_owned_process(process)
        flush_file(out)
        flush_file(err)
    record = {**identity, 'returncode': process.returncode, 'timed_out': timed_out,
              'stdout': stdout_file.read_bytes().decode('utf8', errors='replace'),
              'stderr': stderr_file.read_bytes().decode('utf8', errors='replace')}
    durable_write(folder / log_name, json_text(record).encode('utf8'))
    if timed_out or process.returncode:
        failure = child_failure(record['stderr'], initializing='"host"' not in record['stdout'])
        raise BridgeError(f'{failure} (exit={process.returncode}, timeout={timed_out}). Diagnostic {folder / log_name}')
    try:
        host, events = read_events(record['stdout'], pid=process.pid, desktop=desktop.name)
    except ValueError as exc:
        raise BridgeError('NATIVE_PROTOCOL: incomplete or invalid receipt') from exc
    return {**identity, 'dep_flags': host['dep_flags'], 'private_desktop': True,
            'log': str(folder / log_name)}, events


def _invoke(executable: Path, dll: Path, folder: Path, kind: str, operation: str,
            output: Path | None = None, log_name: str = 'invoke.json', *, guard_process: bool = False) -> dict:
    # The old DLL also corrupts WT/WL coordinate headers at long save paths,
    # not just persistent WP buffers. Keep every native data path short.
    with NativePathAlias(folder) as alias:
        if output is not None and output.parent.resolve() != folder.resolve():
            raise BridgeError('NATIVE_OUTPUT_FOLDER')
        args = [str(executable), _native_opcode(operation), str(dll),
                str(alias.path / ('input' + {0:'.wl',1:'.wt',2:'.wp'}[KINDS[kind]])),
                str(KINDS[kind]), str(alias.path / output.name) if output else '-',
                str(alias.path / 'updates.txt')]
        result, events = (_run_child(args, folder, log_name, guard_process=True)
                          if guard_process else _run_child(args, folder, log_name))
    try:
        count = [e for e in events if e.get('event') == 'count'][-1]
        bounds = next((e['native_bounds'] for e in events if e.get('event') == 'bounds'), None)
        return {**result, 'native_type': kind, 'active': count['active'],
                'record_upper_bound': count['record_upper_bound'], 'native_bounds': bounds}
    except (IndexError, KeyError) as exc:
        raise BridgeError('NATIVE_PROTOCOL: missing native count') from exc


def native_file_info(root: str | Path, file: str, expected_sha256: str) -> dict:
    bridge = Bridge(root)
    path = Path(file).resolve(strict=True)
    blob, reader, _ = read_native(path)
    if sha(blob) != expected_sha256:
        raise BridgeError('STALE_SOURCE')
    executable, dll = _execution_configuration(bridge.root)
    # TemporaryDirectory removes only the snapshot and logs it created here.
    with tempfile.TemporaryDirectory(prefix='native-read-', dir=bridge.root / 'work') as temporary:
        folder = Path(temporary)
        snapshot = folder / ('input' + path.suffix.lower())
        snapshot.write_bytes(blob)
        try:
            result = _invoke(executable, dll, folder, reader.shapeType, 'inspect')
        except BridgeError as exc:
            diagnostics = bridge.root/'work/native-read-failures'
            diagnostics.mkdir(exist_ok=True)
            retained = diagnostics/(folder.name+'.json')
            record = folder/'invoke.json'
            retained.write_text(json_text({'file':str(path),'expected_sha256':expected_sha256,
                'error':str(exc),'native':json.loads(record.read_text(encoding='utf8')) if record.exists() else None}),encoding='utf8')
            raise BridgeError(f'NATIVE_READ_FAILED: retained diagnostic {retained}; {exc}') from exc
        if result['active'] != len(reader.geom):
            raise BridgeError('NATIVE_COUNT_MISMATCH: reader and BAS60 disagree')
        result.pop('log')
    if path.read_bytes() != blob:
        raise BridgeError('STALE_DURING_NATIVE_READ')
    return {**result, 'file': str(path), 'sha256': sha(blob), 'source_preserved': True,
            'warnings': [*result.get('warnings', []), *stale_attribute_headers(blob)],
            'mode': 'isolated_native_x86', 'profile': 'mapgis-6.7-051118-bas60-v1',
            'scope': 'saved file opened by BAS60 in a fresh process; no live editor state'}


def native_file_info_warm(root: str | Path, file: str, expected_sha256: str, *, max_workers: int = 2) -> dict:
    """Read status only. Use native_file_info for a fresh BAS60 bounds receipt."""
    if expected_sha256 is None:
        raise BridgeError('STALE_SOURCE')
    pool = _extension('pools').get_warm_pool(root, max_workers=max_workers)
    return pool.inspect_warm(file, expected_sha256=expected_sha256)


def native_batch_inspect_warm(root: str | Path, files: list[dict], *, prewarm: bool = True,
                              max_workers: int = 4) -> dict:
    """Inspect saved files in input order, warming at most one poolful at a time."""
    if not isinstance(files, list) or any(
            not isinstance(item, dict) or not isinstance(item.get('file'), (str, Path))
            or not isinstance(item.get('expected_sha256'), str) for item in files):
        raise BridgeError('NATIVE_POOL_INPUT: bind file and expected_sha256 for each item')
    pool = _extension('pools').get_warm_pool(root, max_workers=max_workers)
    results = []
    capacity = min(pool.max_workers, max_workers)
    for offset in range(0, len(files), capacity):
        batch = files[offset:offset + capacity]
        if prewarm:
            pool.prewarm(batch)
        for item in batch:
            results.append(pool.inspect_warm(item['file'], expected_sha256=item['expected_sha256']))
    return {'mode': 'warm_pooled_x86', 'count': len(results),
            'reused_count': sum(row['reused_session'] for row in results), 'results': results}


def close_native_warm_pools(root: str | Path | None = None) -> None:
    _extension('pools').close_warm_pools(root)


def _parameters(operation: str, parameters: dict, reader, source: Path | None = None) -> dict:
    if operation == 'resave' and parameters == {}:
        return {}
    if operation == 'feature.append':
        return _append_parameters(parameters, source)
    if operation == 'feature.delete':
        return _delete_parameters(parameters, reader)
    if operation == 'point.move':
        return _move_parameters(parameters, reader)
    if operation == 'point.radius':
        return _radius_parameters(parameters, reader)
    if operation == 'point.style':
        from .point_styles import prepare_point_styles
        return prepare_point_styles(parameters, reader)
    if operation == 'point.text':
        from .point_text import prepare_point_text
        return prepare_point_text(parameters, reader)
    if operation == 'node.move':
        return _node_parameters(parameters, reader, source)
    if operation in {'line.replace', 'arc.replace'}:
        return _replace_parameters(operation, parameters, reader, source)
    if operation in {'line.smooth', 'arc.smooth', 'line.resize', 'line.extend_to'}:
        return _derived_parameters(operation, parameters, reader, source)
    raise BridgeError('NATIVE_OPERATION: supported operations are resave, point.move, point.radius, '
                      'point.style, point.text, line.replace, line.smooth, line.resize, line.extend_to, '
                      'arc.replace, arc.smooth, node.move and feature.delete')


def _append_parameters(parameters, source):
    if source is None or not isinstance(parameters, dict) or set(parameters) != {'file', 'expected_sha256', 'record_ids'}:
        raise BridgeError('APPEND_PARAMETERS: source file, source expected_sha256 and source record_ids required')
    incoming, *_ = _extension('append').append_inputs(
        parameters['file'], parameters['expected_sha256'], parameters['record_ids'],
        {'name': 'appended' + source.suffix.lower()}, {'file': str(source), 'expected_sha256': sha(source.read_bytes())})
    return {'file': str(incoming), 'expected_sha256': parameters['expected_sha256'],
            'record_ids': list(parameters['record_ids'])}


def _derived_parameters(operation, parameters, reader, source):
    if operation in {'line.smooth', 'arc.smooth'}:
        from .smoothing import prepare_smoothing
        result = prepare_smoothing(operation, parameters, reader, source)
    else:
        from .line_editing import prepare_resize, prepare_extend_to
        prepare = prepare_resize if operation == 'line.resize' else prepare_extend_to
        result = prepare(parameters, reader)
    _replace_parameters(_native_opcode(operation), {'updates': result['updates']}, reader, source)
    return result


def _radius_parameters(parameters, reader):
    if reader.crs and reader.crs.is_geographic:
        raise BridgeError('POINT_RADIUS_FRAME: projected or declared local drawing coordinates required')
    updates = parameters.get('updates') if isinstance(parameters, dict) else None
    if (reader.shapeType != 'POINT' or not isinstance(updates, list) or set(parameters) != {'updates'}
            or not 1 <= len(updates) <= 1000):
        raise BridgeError('POINT_RADIUS_UPDATES: explicit WT physical IDs and positive drawing-mm radii required')
    rows = dict(zip(native_ids(reader), reader.point_params['point_type']))
    seen = set()
    for update in updates:
        if not isinstance(update, dict) or set(update) != {'record_id', 'radius_mm'}:
            raise BridgeError('POINT_RADIUS_UPDATES')
        identity, radius = update['record_id'], update['radius_mm']
        if type(identity) is not int or identity in seen or rows.get(identity) not in (2, 3):
            raise BridgeError('POINT_RADIUS_IDS: unique active circle/arc physical IDs required')
        if type(radius) not in (int, float) or not math.isfinite(radius) or radius <= 0:
            raise BridgeError('POINT_RADIUS_VALUE: positive finite drawing millimetres required')
        seen.add(identity)
    return {'updates': sorted(updates, key=lambda u: u['record_id'])}


def _delete_parameters(parameters, reader):
    ids = parameters.get('record_ids') if isinstance(parameters, dict) else None
    if (reader.shapeType not in ('POINT', 'LINE', 'POLYGON') or not isinstance(parameters, dict) or set(parameters) != {'record_ids'}
            or not isinstance(ids, list) or not 1 <= len(ids) <= 1000
            or any(type(rid) is not int for rid in ids) or len(set(ids)) != len(ids)
            or not set(ids).issubset(native_ids(reader))):
        raise BridgeError('DELETE_IDS: 1..1000 unique active WT/WL/WP physical IDs required')
    return {'record_ids': sorted(ids)}


def _node_parameters(parameters, reader, source):
    if (source is None or reader.shapeType != 'POLYGON' or not isinstance(parameters, dict)
            or set(parameters) != {'updates'}):
        raise BridgeError('NODE_UPDATES: saved WP and explicit node_id/x/y updates required')
    validate_wp_topology(source)
    arcs = _wp_arc_records(source)[3]
    nodes = _wp_nodes(arcs)
    updates = parameters['updates']
    if not isinstance(updates, list) or not 1 <= len(updates) <= 1000:
        raise BridgeError('NODE_UPDATES')
    targets = {}
    for update in updates:
        if not isinstance(update, dict) or set(update) != {'node_id', 'x', 'y'}:
            raise BridgeError('NODE_UPDATES')
        identity = update['node_id']
        if type(identity) is not int or identity not in nodes or identity in targets:
            raise BridgeError('NODE_IDS: unique active endpoint identities required')
        if any(type(update[k]) not in (int, float) or not math.isfinite(update[k]) for k in ('x', 'y')):
            raise BridgeError('NODE_COORDINATES')
        targets[identity] = [update['x'], update['y']]
    locations = {}
    for identity, node in nodes.items():
        locations.setdefault(tuple(targets.get(identity, node['coordinates'])), set()).add(identity)
    if any(len(locations[tuple(point)]) > 1 for point in targets.values()):
        raise BridgeError('NODE_COLLISION: merging distinct topology nodes is a separate operation')
    return {'updates': sorted(updates, key=lambda u: u['node_id']), 'arc_updates': _incident_arcs(arcs, targets)}


def _incident_arcs(arcs, targets):
    arc_updates = []
    total = 0
    for aid, arc in arcs.items():
        if not targets.keys() & set(arc['node_ids']):
            continue
        points = [list(p) for p in arc['coordinates']]
        for identity, index in zip(arc['node_ids'], (0, -1)):
            if identity in targets:
                points[index] = targets[identity]
        if all(point == points[0] for point in points[1:]):
            raise BridgeError('NODE_COLLAPSED_ARC')
        total += len(points)
        arc_updates.append({'arc_id': aid, 'coordinates': points})
    if len(arc_updates) > 1000 or total > 1000000:
        raise BridgeError('NODE_BATCH_LIMIT: at most 1000 incident arcs / 1000000 vertices per transaction')
    return sorted(arc_updates, key=lambda u: u['arc_id'])


def _replace_parameters(operation, parameters, reader, source):
    is_arc = operation == 'arc.replace'
    arc_records = None
    if is_arc:
        if reader.shapeType != 'POLYGON' or source is None:
            raise BridgeError('ARC_UPDATES: owned WP and active arc IDs required')
        validate_wp_topology(source)
        arc_records = _wp_arc_records(source)[3]
    key = 'arc_id' if is_arc else 'record_id'
    updates = parameters.get('updates') if isinstance(parameters, dict) else None
    if (reader.shapeType != ('POLYGON' if is_arc else 'LINE') or not isinstance(parameters, dict) or set(parameters) != {'updates'}
            or not isinstance(updates, list) or not 1 <= len(updates) <= 1000):
        raise BridgeError('LINE_UPDATES: explicit active line IDs and complete 2D vertex lists required')
    active, seen, total = set(arc_records if is_arc else native_ids(reader)), set(), 0
    for update in updates:
        if not isinstance(update, dict) or set(update) != {key, 'coordinates'}:
            raise BridgeError('LINE_UPDATES: record_id and coordinates required')
        rid, points = update[key], update['coordinates']
        if type(rid) is not int or rid not in active or rid in seen:
            raise BridgeError('LINE_UPDATES: unique active physical IDs required')
        if (not isinstance(points, list) or not 2 <= len(points) <= 100000
                or any(not isinstance(p, (list, tuple)) or len(p) != 2
                       or any(type(v) not in (int, float) or not math.isfinite(v) for v in p) for p in points)):
            raise BridgeError('LINE_UPDATES: 2..100000 finite XY vertices required')
        if not any(p != points[0] for p in points[1:]):
            raise BridgeError('LINE_UPDATES: collapsed line')
        if is_arc:
            old = arc_records[rid]['coordinates']
            if any(abs(a-b) > 4*max(math.ulp(a), math.ulp(b))
                   for p,q in ((points[0],old[0]),(points[-1],old[-1])) for a,b in zip(p,q)):
                raise BridgeError('ARC_ENDPOINTS: preserve shared endpoints; node relocation is a separate operation')
        seen.add(rid)
        total += len(points)
    if total > 1000000:
        raise BridgeError('LINE_UPDATES: batch vertex limit is 1000000')
    return {'updates': sorted(updates, key=lambda u: u[key])}


def _move_parameters(parameters, reader):
    updates = parameters.get('updates') if isinstance(parameters, dict) else None
    if reader.shapeType != 'POINT' or not isinstance(parameters, dict) or set(parameters) != {'updates'} or not isinstance(updates, list) or not 1 <= len(updates) <= 1000:
        raise BridgeError('POINT_UPDATES: 1..1000 explicit active point IDs and finite x/y required')
    active, seen = set(native_ids(reader)), set()
    for update in updates:
        if not isinstance(update, dict) or set(update) != {'record_id', 'x', 'y'}:
            raise BridgeError('POINT_UPDATES: record_id, x and y required')
        rid = update['record_id']
        if type(rid) is not int or rid not in active or rid in seen:
            raise BridgeError('POINT_UPDATES: unique active physical IDs required')
        seen.add(rid)
        if any(type(update[k]) not in (int, float) or not math.isfinite(update[k]) for k in ('x', 'y')):
            raise BridgeError('POINT_UPDATES: finite numeric x/y required')
    return {'updates': sorted(updates, key=lambda u:u['record_id'])}


def _native_commands(operation: str, parameters: dict, source: Path) -> str:
    operation = _native_opcode(operation)
    if operation=='point.style':
        from .point_styles import native_commands
        return native_commands(parameters)
    if operation=='point.text':
        from .point_text import native_commands
        return native_commands(parameters)
    if operation=='node.move':return _native_commands('arc.replace',{'updates':parameters['arc_updates']},source)
    if operation=='point.radius':return ' '.join(f"{u['record_id']} {u['radius_mm']!r}" for u in parameters['updates'])
    if operation == 'feature.delete':
        return ' '.join(str(rid) for rid in parameters['record_ids'])
    if operation == 'resave':
        return ''
    # The exported raw API uses stored drawing coordinates. Its 2/3 argument
    # describes coordinate dimension, not map units. Reuse the pinned reader's
    # CRS decoder to invert the same factor used for independent readback.
    from pymapgis.reader import _read_crs
    _, factor = _read_crs(io.BytesIO(source.read_bytes()))
    if not math.isfinite(factor) or factor <= 0:
        raise BridgeError('NATIVE_COORDINATE_SCALE')
    if operation == 'point.move':
        return ' '.join(f"{u['record_id']} {u['x']/factor!r} {u['y']/factor!r}" for u in parameters['updates'])
    if operation in {'line.replace', 'arc.replace'}:
        key = 'arc_id' if operation == 'arc.replace' else 'record_id'
        return ' '.join(f"{u[key]} {len(u['coordinates'])} " +
            ' '.join(f'{x/factor!r} {y/factor!r}' for x,y in u['coordinates']) for u in parameters['updates'])
    raise BridgeError('NATIVE_OPERATION')


def _validate(source: Path, candidate: Path, operation: str, parameters: dict) -> tuple[bytes, dict]:
    operation = _native_opcode(operation)
    source_data = read_native(source)
    candidate_data = read_native(candidate)
    before, blob = source_data[0], candidate_data[0]
    # The comparison API caps the displayed rows at 1000. Its full counts and
    # per-list truncation flags are authoritative, even for a 1000-ID request.
    comparison = compare_native_files(str(source), str(candidate), limit=1000)
    if comparison['before']['sha256'] != sha(before) or comparison['after']['sha256'] != sha(blob):
        raise BridgeError('STALE_DURING_READ: native file changed during validation')
    if candidate_data[1].shapeType == 'POLYGON':
        comparison['native_topology'] = {'source': validate_wp_topology(source, native_data=source_data),
                                         'candidate': validate_wp_topology(candidate, native_data=candidate_data)}
        if operation in {'resave', 'arc.replace', 'node.move'}:
            comparison['auxiliary_attributes'] = _check_auxiliary(source_data, candidate_data)
    (source.parent / 'validation-comparison.json').write_text(json_text(comparison), encoding='utf8')
    removed = set(parameters.get('record_ids', [])) if operation == 'feature.delete' else set()
    _check_record_set(comparison, operation, removed, before, blob)
    if operation in {'arc.replace', 'node.move'}:
        old_arcs = _wp_arc_records(source, native_data=source_data)[3]
        new_arcs = _wp_arc_records(candidate, native_data=candidate_data)[3]
        allowed = _check_arcs(old_arcs, new_arcs, operation, parameters, comparison)
    else:
        allowed = {u['record_id'] for u in parameters.get('updates', [])}
    _check_changes(comparison, operation, parameters, removed, allowed)
    if operation == 'point.style':
        from .point_styles import validate_saved_styles
        comparison.update(validate_saved_styles(source, candidate, parameters))
    elif operation == 'point.text':
        from .point_text import validate_saved_texts
        comparison.update(validate_saved_texts(source, candidate, parameters))
    elif operation == 'point.radius':
        _check_radii(parameters, source_data, candidate_data)
        comparison['native_point_radius_and_bounds_verified'] = True
    elif operation in {'point.move', 'line.replace'}:
        _check_vertices(candidate_data[1], operation, parameters)
    return blob, comparison


def _region_count(comparison, side, data):
    headers = comparison.get('header_metadata') or {}
    count = headers.get(side, {}).get('header_region_count')
    if count is None:
        pair = headers.get('header_region_count')
        if isinstance(pair, dict):
            count = pair.get(side)
    raw_count = struct.unpack_from('<I', data, 276)[0]
    if count is None:
        return raw_count
    if count != raw_count:
        raise BridgeError('NATIVE_RESULT_DIFF: inconsistent WP region metadata')
    return count


def _check_record_set(comparison, operation, removed, before, blob):
    counts = comparison.get('counts', {})
    try:
        matches = (int(counts.get('removed', -1)) == len(removed)
                   and not comparison.get('ids_truncated', {}).get('removed', False)
                   and set(comparison.get('removed_ids', [])) == removed
                   and comparison['before']['count'] - comparison['after']['count'] == len(removed))
    except (TypeError, ValueError):
        matches = False
    if not matches:
        raise BridgeError(f'NATIVE_RESULT_DIFF: deletion mismatch (requested {len(removed)}, '
                          f'reported {counts.get("removed")})')
    metadata = dict(comparison['metadata_changes'])
    if operation == 'feature.delete':
        wp = 'native_topology' in comparison
        for side, data, phase in (('before', before, 'source'), ('after', blob, 'candidate')):
            active = comparison[side]['count']
            header = struct.unpack_from('<I', data, 260)[0]
            if wp:
                topology = comparison['native_topology'][phase]
                if header != topology['active_arcs']:
                    raise BridgeError('NATIVE_RESULT_DIFF: WP arc count differs from topology')
                header = _region_count(comparison, side, data)
                if topology['regions'] != active:
                    raise BridgeError('NATIVE_RESULT_DIFF: inconsistent WP region metadata')
            if header != active:
                raise BridgeError('NATIVE_RESULT_DIFF: unexpected native active-count change')
        # Older comparators expose offset 260 as header_record_count for all types.
        metadata.pop('header_record_count', None)
        if wp:
            metadata.pop('header_arc_count', None)
            metadata.pop('header_region_count', None)
    if metadata or counts['added']:
        raise BridgeError('NATIVE_RESULT_DIFF: records or coordinate metadata changed unexpectedly')


def _check_auxiliary(source_data, candidate_data):
    from .attributes import _attribute_table
    before, _, source_sections = source_data
    blob, _, candidate_sections = candidate_data
    auxiliary = {}
    for kind, index in [('arc', 2), ('node', 5)]:
        original = _attribute_table(before, source_sections, index)
        if not original or original['count'] <= 1:
            continue
        actual = _attribute_table(blob, candidate_sections, index)
        if not actual or any(original[k] != actual[k] for k in ('count', 'width', 'descriptors')):
            raise BridgeError('NATIVE_AUXILIARY_ATTRIBUTES_CHANGED: ' + kind + ' schema')
        old, new = original['data'], actual['data']
        length = original['count'] * original['width']
        if before[old:old+length] != blob[new:new+length]:
            raise BridgeError('NATIVE_AUXILIARY_ATTRIBUTES_CHANGED: ' + kind + ' records')
        auxiliary[kind] = {'records_byte_identical': True, 'stored_rows': original['count'] - 1}
    return auxiliary


def _different(left, right):
    return len(left) != len(right) or any(abs(a-b) > 4*max(math.ulp(a), math.ulp(b)) for a, b in zip(left, right))


def _check_arcs(old_arcs, new_arcs, operation, parameters, comparison):
    if old_arcs.keys() != new_arcs.keys():
        raise BridgeError('NATIVE_ARC_IDENTITY_CHANGED')
    field = 'arc_updates' if operation == 'node.move' else 'updates'
    updates = {u['arc_id']: u['coordinates'] for u in parameters[field]}
    allowed = set()
    for aid, old in old_arcs.items():
        new = new_arcs[aid]
        if any(old[k] != new[k] for k in ('owner_region_ids', 'node_ids', 'style')):
            raise BridgeError('NATIVE_ARC_METADATA_CHANGED')
        expected = updates.get(aid, old['coordinates'])
        actual = new['coordinates']
        if len(expected) != len(actual) or any(_different(p, q) for p, q in zip(actual, expected)):
            raise BridgeError('NATIVE_ARC_GEOMETRY_READBACK')
        if aid in updates:
            allowed.update(old['owner_region_ids'])
    comparison['edited_arc_ids'] = sorted(updates)
    if operation == 'node.move':
        old_nodes, new_nodes = _wp_nodes(old_arcs), _wp_nodes(new_arcs)
        expected_nodes = {u['node_id']: [u['x'], u['y']] for u in parameters['updates']}
        if old_nodes.keys() != new_nodes.keys():
            raise BridgeError('NATIVE_NODE_IDENTITY_CHANGED')
        for nid, old in old_nodes.items():
            actual = new_nodes[nid]
            if any(old[k] != actual[k] for k in ('incident_arc_ids', 'owner_region_ids')):
                raise BridgeError('NATIVE_NODE_TOPOLOGY_CHANGED')
            if _different(expected_nodes.get(nid, old['coordinates']), actual['coordinates']):
                raise BridgeError('NATIVE_NODE_GEOMETRY_READBACK')
        comparison['edited_node_ids'] = sorted(expected_nodes)
    return allowed


def _check_changes(comparison, operation, parameters, removed, allowed):
    styles = {u['record_id']: u['style'] for u in parameters['updates']} if operation == 'point.style' else {}
    for change in comparison['changes']:
        rid = change['record_id']
        if operation == 'feature.delete' and change['status'] == 'removed' and rid in removed:
            continue
        if rid in allowed and not change['attributes'] and change['geometry'] is None:
            if operation == 'point.text' and change['changed_fields'] == ['text']:
                continue
            if change['text'] is None:
                if operation == 'point.radius' and change['changed_fields'] == ['radius_mm']:
                    continue
                if operation == 'point.style' and set(change['changed_fields']) <= set(styles[rid]):
                    continue
        if (operation not in {'point.move', 'line.replace', 'arc.replace', 'node.move'}
                or rid not in allowed or change['changed_fields'] != ['geometry']):
            raise BridgeError('NATIVE_RESULT_DIFF: unrequested geometry, attributes, style or text changed')
    if comparison['counts']['changed'] > len(allowed) or comparison.get('ids_truncated', {}).get('changed'):
        raise BridgeError('NATIVE_RESULT_DIFF: unrequested record changes')


def _check_radii(parameters, source_data, candidate_data):
    from .comparison import _extract_style, _diff_dicts
    before, old_reader, source_sections = source_data
    blob, reader, candidate_sections = candidate_data
    old_rows = {rid: i for i, rid in enumerate(native_ids(old_reader))}
    new_rows = {rid: i for i, rid in enumerate(native_ids(reader))}
    for update in parameters['updates']:
        identity, radius = update['record_id'], update['radius_mm']
        expected = _extract_style(old_reader, old_rows[identity]) | {'radius_mm': radius}
        if _diff_dicts(expected, _extract_style(reader, new_rows[identity])):
            raise BridgeError('NATIVE_POINT_RADIUS_READBACK')
        x, y = struct.unpack_from('<2d', before, source_sections[0][0] + identity*93 + 7)
        actual = struct.unpack_from('<4d', blob, candidate_sections[3][0] + identity*32)
        if _different(actual, [x-radius, y-radius, x+radius, y+radius]):
            raise BridgeError('NATIVE_POINT_RADIUS_BOUNDS')


def _check_vertices(reader, operation, parameters):
    row_by_id = dict(zip(native_ids(reader), reader.geom))
    for update in parameters['updates']:
        geometry = row_by_id[update['record_id']]
        expected = update['coordinates'] if operation == 'line.replace' else [[update['x'], update['y']]]
        actual = list(geometry.coords)
        if len(expected) != len(actual) or any(_different(p, q) for p, q in zip(actual, expected)):
            raise BridgeError('NATIVE_GEOMETRY_READBACK: saved vertices differ')


def _journal(before: bytes, after: bytes) -> list[dict]:
    if len(before) != len(after) or layout_signature(before) != layout_signature(after):
        return []  # Original BLOB remains available; structural rollback never guesses.
    changes, index = [], 0
    while index < len(before):
        if before[index] == after[index]:
            index += 1
            continue
        start = index
        while index < len(before) and before[index] != after[index]:
            index += 1
        changes.append({'offset': start, 'before': before[start:index].hex(), 'after': after[start:index].hex(),
                        'record_id': 0, 'group': 'native', 'field': 'native_saved_bytes'})
    return changes


def _finish_request(bridge, request_id, expected, receipt, *, after=None, changes=None):
    """Compare and swap the observed state. On a race return the actual winner."""
    with bridge.connect() as db:
        if after is None:
            cursor = db.execute("UPDATE commands SET state='FAILED',receipt=? WHERE id=? AND state=?",
                                (json_text(receipt), request_id, expected))
        else:
            cursor = db.execute("UPDATE commands SET state='PREPARED',after_blob=?,changes=?,receipt=? "
                                "WHERE id=? AND state=?",
                                (after, json_text(changes), json_text(receipt), request_id, expected))
        if cursor.rowcount == 1:
            return None
        current = db.execute('SELECT state,receipt FROM commands WHERE id=?', (request_id,)).fetchone()
        if current is None:
            raise BridgeError('NATIVE_REQUEST_MISSING: the command disappeared during completion')
        return bridge._receipt(current)


def prepare_native_operation(bridge: Bridge, operation: str, file: str, expected_sha256: str,
                             parameters: dict, request_id: str) -> dict:
    retire_file_from_warm_pools = _extension('pools').retire_file_from_warm_pools

    if operation=='feature.append':raise BridgeError('APPEND_ENTRY: use prepare_native_subset with target, or native_workspace edit feature.append')
    path = bridge.owned_path(file)
    request_id = bridge.request_id(request_id)
    before, reader, _ = read_native(path)
    if sha(before) != expected_sha256:
        raise BridgeError('STALE_SOURCE')
    parameters = _parameters(operation, parameters, reader, path)
    payload = {'version': 1, 'kind': 'NATIVE', 'operation': operation, 'source': str(path),
               'sha256': expected_sha256, 'parameters': parameters}
    payload_hash = sha(json_text(payload).encode())
    with bridge.connect() as db:
        old = db.execute('SELECT * FROM commands WHERE id=?', (request_id,)).fetchone()
        if old:
            if old['payload_hash'] != payload_hash:
                raise BridgeError('REQUEST_ID_CONFLICT')
            return bridge._receipt(old)  # RUNNING/FAILED is reconciled, never blindly replayed.
    executable, dll = _execution_configuration(bridge.root)
    folder = bridge.destination_path(bridge.root / 'work' / 'native-jobs' / sha(request_id.encode())[:24])
    output = bridge.destination_path(bridge.root / 'deliverables' / 'native' / request_id / path.name)
    receipt = {'id': request_id, 'kind': 'NATIVE', 'operation': operation, 'source': str(path),
               'source_sha256': expected_sha256, 'output': str(output), 'stage': str(folder),
               'mode': 'isolated_native_x86', 'parameters': parameters, 'profile': 'mapgis-6.7-051118-bas60-v1'}
    with bridge.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        old = db.execute('SELECT * FROM commands WHERE id=?', (request_id,)).fetchone()
        if old:
            if old['payload_hash'] != payload_hash:
                raise BridgeError('REQUEST_ID_CONFLICT')
            return bridge._receipt(old)
        if folder.exists():
            raise BridgeError('NATIVE_STAGE_CONFLICT: inspect the previous staging directory')
        producer = {'pid': os.getpid(), 'start': psutil.Process().create_time()}
        db.execute('INSERT INTO commands VALUES (?,?,?,?,?,?,?,?)',
                   (request_id, payload_hash, 'RUNNING', str(path), before, b'', '[]',
                    json_text(receipt | {'producer': producer})))
    try:
        retire_file_from_warm_pools(path, reason='native_edit')
        folder.mkdir(parents=True)
        snapshot = folder / ('input' + path.suffix.lower())
        snapshot.write_bytes(before)
        commands = _native_commands(operation, parameters, snapshot)
        (folder / 'updates.txt').write_text(commands,encoding='ascii')
        candidate = folder / ('candidate' + path.suffix.lower())
        execution = _invoke(executable, dll, folder, reader.shapeType, operation, candidate)
        after, comparison = _validate(snapshot, candidate, operation, parameters)
        # A different worker process opens the exact saved candidate bytes.
        reopen = folder / 'reopen'
        reopen.mkdir()
        (reopen / snapshot.name).write_bytes(after)
        reopened = _invoke(executable, dll, reopen, reader.shapeType, 'inspect')
        if execution['pid'] == reopened['pid'] or reopened['active'] != len(read_native(candidate)[1].geom):
            raise BridgeError('NATIVE_REOPEN_MISMATCH')
        if path.read_bytes() != before or snapshot.read_bytes() != before or candidate.read_bytes() != after:
            raise BridgeError('STALE_DURING_NATIVE_OPERATION')
        changes = _journal(before, after)
        receipt.update(candidate_sha256=sha(after), native_execution=execution, native_reopen=reopened,
                       comparison=comparison, changes=changes,
                       recovery='same_layout_byte_spans' if changes or before == after else 'preserved_source_snapshot',
                       rollback_source=str(snapshot), source_preserved=True)
        winner = _finish_request(bridge, request_id, 'RUNNING', receipt, after=after, changes=changes)
    except Exception as exc:
        receipt['failure'] = str(exc)
        winner = _finish_request(bridge, request_id, 'RUNNING', receipt)
        if winner is not None:
            return winner
        raise
    finally:
        # A reader could have opened another clean buffer while the edit was running.
        retire_file_from_warm_pools(path, reason='native_edit')
    return winner or {**receipt, 'state': 'PREPARED'}


def completed_native_child(folder: Path,log_name: str):
    """Read one owned child's durable receipt; never restart its operation.

    None means the original child is still running within its original deadline.
    The PID is reconciled with creation time and executable before termination.
    """
    start_file = folder / (log_name + '.started.json')
    started = {}
    if start_file.exists():
        started = json.loads(start_file.read_bytes())
        executable = Path(__file__).resolve().parent / 'bin/MapgisNativeWorker.exe'
        if Path(started['executable']).resolve() == executable:
            try:
                process = matching_process(started['pid'], started['process_start'], executable=executable)
                if process is not None:
                    if time.time() - started['process_start'] <= 35:
                        return None
                    # The original deadline still applies after parent loss.
                    process.terminate()
                    process.wait(timeout=5)
            except psutil.NoSuchProcess:
                pass
            except psutil.AccessDenied as exc:
                raise BridgeError('NATIVE_CHILD_IDENTITY_UNAVAILABLE: do not replay or terminate by name') from exc
    try:
        return read_child_receipt(folder, log_name, started)
    except ValueError as exc:
        raise BridgeError(str(exc)) from exc


def reconcile_native_request(bridge: Bridge, request_id: str) -> dict:
    """Validate a durable candidate after an interrupted parent; never repeat an edit."""
    bridge.request_id(request_id)
    with bridge.connect() as db:
        row=db.execute('SELECT * FROM commands WHERE id=?',(request_id,)).fetchone()
    if row is None:raise BridgeError('Unknown request_id')
    receipt=bridge._receipt(row)
    if receipt.get('kind') not in ('NATIVE','NATIVE_PLOT'):
        raise BridgeError('NATIVE_REQUEST_REQUIRED')
    if row['state'] not in ('RUNNING','FAILED'):return bridge.status(request_id)
    producer = receipt.pop('producer', None) or {}
    if row['state'] == 'RUNNING' and is_producer_alive(producer.get('pid'), producer.get('start')):
        return {**receipt, 'native_producer': 'RUNNING', 'replayed': False}
    folder=bridge.destination_path(receipt['stage'])
    log_name='native-plot.json' if receipt['kind']=='NATIVE_PLOT' else 'invoke.json'
    try:
        recovered=completed_native_child(folder,log_name)
        if recovered is None:return {**receipt,'state':row['state'],'native_child':'RUNNING','replayed':False}
        host,events=recovered
        from .native_paths import cleanup_aliases
        cleanup_aliases(folder)
        recovery_id=uuid.uuid4().hex[:12]
        if receipt['kind']=='NATIVE':
            executable, dll = _execution_configuration(bridge.root)
            retire_file_from_warm_pools = _extension('pools').retire_file_from_warm_pools
            source=bridge.owned_path(receipt['source'])
            retire_file_from_warm_pools(source, reason='native_edit')
            if source.read_bytes()!=row['before_blob']:raise BridgeError('STALE_SOURCE')
            snapshot=folder/('input'+source.suffix.lower())
            if snapshot.read_bytes()!=row['before_blob']:raise BridgeError('NATIVE_SNAPSHOT_CHANGED')
            candidate=folder/('candidate'+source.suffix.lower())
            after,comparison=_validate(snapshot,candidate,receipt['operation'],receipt['parameters'])
            _,reader,_=read_native(candidate)
            reopen=folder/('reconciled-'+recovery_id);reopen.mkdir()
            (reopen/snapshot.name).write_bytes(after)
            fresh=_invoke(executable,dll,reopen,reader.shapeType,'inspect')
            if fresh['active']!=len(reader.geom) or candidate.read_bytes()!=after:
                raise BridgeError('NATIVE_REOPEN_MISMATCH')
            changes=_journal(row['before_blob'],after)
            receipt.update(candidate_sha256=sha(after),comparison=comparison,native_reopen=fresh,
                           changes=changes,rollback_source=str(snapshot),source_preserved=True,
                           recovery='same_layout_byte_spans' if changes or after==row['before_blob'] else 'preserved_source_snapshot')
        else:
            plot = _extension('plot')
            if (folder/'source-manifest.json').read_bytes()!=row['before_blob']:raise BridgeError('PLOT_SNAPSHOT_CHANGED')
            drawn=[e for e in events if e.get('event')=='layer_drawn']
            layers=receipt.get('layers',receipt['sources'])
            if len(drawn)!=len(layers) or any(e.get('index')!=i or e.get('records')!=layers[i]['count'] for i,e in enumerate(drawn)):
                raise BridgeError('PLOT_INCOMPLETE_LAYERS')
            if any(sha(Path(x['file']).read_bytes())!=x['sha256'] for x in receipt['sources']):raise BridgeError('STALE_SOURCE')
            recovery=folder/('reconciled-'+recovery_id);recovery.mkdir()
            candidate=folder/'candidate.eps'
            if receipt.get('plot_protocol')=='native_level2_ps':
                postscript=folder/'candidate.ps';saved=[e for e in events if e.get('event')=='plot_saved']
                if len(saved)!=1 or saved[0]['sha256']!=sha(postscript.read_bytes()):raise BridgeError('PLOT_POSTSCRIPT_CHANGED')
                recovered=recovery/'candidate.eps'
                receipt['normalization']=plot.normalize_native_ps(plot._ghostscript(bridge.root),recovery,postscript,recovered,receipt['view']['paper_mm'])
                # No DLL is called again. The durable native PS is interpreted
                # into a new validated candidate after an interrupted parent.
                candidate=recovered
            after=candidate.read_bytes()
            eps=plot.validate_eps(candidate,receipt['view']['paper_mm'])
            pixels=plot._render_check(plot._ghostscript(bridge.root),recovery,candidate,receipt['view']['paper_mm'])
            if candidate.read_bytes()!=after:raise BridgeError('PLOT_CANDIDATE_CHANGED')
            changes=[]
            receipt.update(candidate_sha256=sha(after),eps=eps,render_check=pixels,source_preserved=True)
        receipt.setdefault('native_execution',{'pid':host['pid'],'dep_flags':host['dep_flags'],
            'original_exit_code':host['original_exit_code'],'completion_receipt_recovered':True,'log':str(folder/log_name)})
        receipt.update(reconciled_after_interruption=True,replayed=False)
        receipt.pop('failure',None)
        winner = _finish_request(bridge, request_id, row['state'], receipt, after=after, changes=changes)
        return winner or {**receipt, 'state': 'PREPARED'}
    except Exception as exc:
        receipt['failure'] = str(exc)
        winner = _finish_request(bridge, request_id, row['state'], receipt)
        if winner is not None:
            return winner
        raise
