"""Non-server installed6.7 UI adapter, disabled until its explicit local opt-in.

The low-level helper always creates a private desktop and a new contained app.
This adapter never attaches to an existing application or accepts an HWND/PID
outside its own latest observation. Existing3BN/3DM tools remain separate.
"""
from __future__ import annotations

import json
from pathlib import Path, PureWindowsPath
import re
import shutil

from .foundation import BridgeError, file_sha
from .native_ui_core import NativeUIClient, digest, save
from .native_ui.session import PrivateControlClient, _configuration, _enabled, _profile, _relative, run_action
from .ui_macros import VerifiedUIMacroRunner


def _name(value):
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z][A-Za-z0-9_.-]{0,79}', value) or PureWindowsPath(value).is_reserved():
        raise BridgeError('PRIVATE_CONTROL_NAME')
    return value


def _stage_bindings(bridge, staged, inputs, outputs):
    bindings = {}; sources = []; total = 0
    for entry in inputs:
        if not isinstance(entry, dict) or not {'id','file','expected_sha256'} <= set(entry) or set(entry)-{'id','file','expected_sha256','dependencies'}:
            raise BridgeError('PRIVATE_CONTROL_INPUT')
        identity = _name(entry['id'])
        if identity in bindings: raise BridgeError('PRIVATE_CONTROL_DUPLICATE_BINDING')
        source = bridge.owned_path(entry['file']); original_name = source.name
        members = [{'file':str(source),'expected_sha256':entry['expected_sha256'],'name':original_name}]+entry.get('dependencies', [])
        seen = set()
        for member in members:
            if set(member) != {'file','expected_sha256','name'}: raise BridgeError('PRIVATE_CONTROL_DEPENDENCY')
            relative = _relative(member['name']); key = relative.as_posix().casefold()
            if key in seen: raise BridgeError('PRIVATE_CONTROL_MEMBER_COLLISION')
            seen.add(key); path = bridge.owned_path(member['file'])
            if file_sha(path) != member['expected_sha256']: raise BridgeError('STALE_SOURCE')
            total += path.stat().st_size
            if total > 1024**3: raise BridgeError('PRIVATE_CONTROL_INPUT_LIMIT_1GIB')
            target = staged/'inputs'/identity/relative; target.parent.mkdir(parents=True,exist_ok=True)
            shutil.copyfile(path,target)
            if file_sha(target) != member['expected_sha256']: raise BridgeError('STALE_SOURCE')
            sources.append({'file':str(path),'sha256':member['expected_sha256']})
        bindings[identity] = {'role':'input','relative':str(Path('inputs')/identity/original_name)}
    for entry in outputs:
        if not isinstance(entry,dict) or set(entry)-{'id','name','directory'} or not {'id','name'} <= set(entry):
            raise BridgeError('PRIVATE_CONTROL_OUTPUT')
        identity = _name(entry['id']); name = _relative(entry['name'])
        if identity in bindings: raise BridgeError('PRIVATE_CONTROL_DUPLICATE_BINDING')
        if type(entry.get('directory',False)) is not bool: raise BridgeError('PRIVATE_CONTROL_DIRECTORY_FLAG')
        target = staged/'outputs'/identity/name
        target.parent.mkdir(parents=True,exist_ok=True)
        if entry.get('directory'): target.mkdir()
        bindings[identity] = {'role':'output','relative':str(Path('outputs')/identity/name)}
    return {'bindings': bindings, 'sources': sources}


def _open_session(bridge, module, session_id, parameters, profiles, cfg):
    folder = bridge.destination_path(bridge.root/'work/private-controls'/digest(session_id)[:24])
    controller = folder/'controller.json'
    _enabled(bridge.root)
    if module not in profiles: raise BridgeError('PRIVATE_CONTROL_MODULE_NOT_ALLOWED')
    if set(parameters)-{'inputs','outputs','idle_seconds'}: raise BridgeError('PRIVATE_CONTROL_OPEN_PARAMETERS')
    inputs, outputs = parameters.get('inputs', []), parameters.get('outputs', [])
    if not isinstance(inputs, list) or not isinstance(outputs, list) or len(inputs)>30 or len(outputs)>30:
        raise BridgeError('PRIVATE_CONTROL_FILE_LIMITS')
    profile = profiles[module]
    exe = (Path(cfg['mapgis_installation'])/'program'/profile['executable']).resolve(strict=True)
    if file_sha(exe) != profile['sha256']: raise BridgeError('PRIVATE_CONTROL_BUILD_MISMATCH')
    from .native_backend import ensure_license_server
    ensure_license_server(bridge.root, cfg)
    payload = {'module': module, 'parameters': parameters, 'executable_sha256': profile['sha256']}
    if controller.exists():
        record = json.loads(controller.read_text(encoding='utf8'))
        if record['payload_sha256'] != digest(payload): raise BridgeError('PRIVATE_CONTROL_SESSION_CONFLICT')
        return private_control(bridge, 'status', session_id=session_id)
    folder.mkdir(parents=True)
    save(controller, {'session_id':session_id,'module':module,'payload_sha256':digest(payload),'payload':payload})
    runtime = folder/'control'; staged = folder/'staged'; staged.mkdir()
    try:
        save(folder/'bindings.json', _stage_bindings(bridge, staged, inputs, outputs))
        installation = Path(cfg['mapgis_installation'])
        NativeUIClient.start(exe,profile['sha256'],runtime,idle_seconds=parameters.get('idle_seconds',900),
            mapgis_environment={'system_library':str(installation/('SuvSlib' if module=='survey' else 'Slib')),
                'color_library':str(installation/'CLIB')})
        # Move prepared copies only after the helper has established its own
        # files directory. No file-open command is sent before this finishes.
        for branch in staged.iterdir():
            destination = runtime/'files'/branch.name
            if destination.exists():
                for member in branch.iterdir(): shutil.move(str(member),destination/member.name)
                branch.rmdir()
            else: shutil.move(str(branch),destination)
        save(folder/'open-state.json',{'state':'OPEN','runtime':str(runtime)})
        return private_control(bridge,'status',session_id=session_id)
    except Exception as exc:
        save(folder/'open-state.json',{'state':'FAILED','error':str(exc)})
        if (runtime/'status.json').is_file():
            try: PrivateControlClient(runtime).close('failed-open-cleanup',discard=True)
            except Exception: pass  # Durable runtime status/identity remain available to reconcile.
        raise


def private_control(bridge, action, module='', session_id='', parameters=None, request_id='', token=None):
    parameters = {} if parameters is None else parameters
    if not isinstance(parameters, dict): raise BridgeError('PRIVATE_CONTROL_PARAMETERS')
    profiles = _profile()['modules']; cfg = _configuration(bridge.root)
    if action == 'policy':
        return {'scope': 'Only existing installed6.7 non-server modules, task copies and newly owned private processes.',
            'enabled': cfg.get('native_general_private_ui') is True,
            'modules': profiles, 'attach_existing_process': False, 'desktop_input_used': False,
            'operations': ['set_text', 'button', 'command', 'set_check', 'select', 'pointer', 'key', 'capture', 'tree_items', 'tree'],
            'macro_action': 'macro',
            'state_semantics': 'POSTED_NOT_COMPLETION_PROOF is input acceptance only. Observe and independently validate native output.',
            'excluded': ['server-dependent modules', 'system input/clipboard changes', 'arbitrary executable paths', 'unobserved windows/commands'],
            'validation': 'Owned synthetic GUI controls and file output tested. General non-server private UI authorized; per-module execution evidence is recorded separately.'}
    session_id = bridge.request_id(session_id)
    if action == 'macro':
        _enabled(bridge.root)
        if set(parameters)-{'steps', 'artifact_checks', 'timeout_seconds'}:
            raise BridgeError('UI_MACRO_PARAMETERS')
        runner = VerifiedUIMacroRunner.with_callbacks(
            bridge, session_id, action_runner=private_control, path_resolver=_relative)
        return runner.run(parameters.get('steps'), parameters.get('artifact_checks', ()),
                    request_id=request_id, timeout_seconds=parameters.get('timeout_seconds', 4))
    if action == 'open':
        return _open_session(bridge, module, session_id, parameters, profiles, cfg)
    return run_action(bridge, action, session_id=session_id, parameters=parameters,
                      request_id=request_id, token=token)
