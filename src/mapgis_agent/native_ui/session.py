"""Actions on an already owned session. Launch authorization stays in the adapter."""
from __future__ import annotations

import json
import os
from pathlib import Path, PureWindowsPath
import re
import time
import uuid

from ..foundation import BridgeError, sha
from ..native_runtime.process import is_producer_alive
from ..native_ui_core import NativeUIClient, digest, encoded


class PrivateControlClient(NativeUIClient):
    """Publish to the existing Windows helper with a non-overwriting rename."""

    def request(self, request_id, action, *, token=None, parameters=None, timeout=12):
        if not isinstance(request_id, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,99}', request_id):
            raise ValueError('PRIVATE_UI_REQUEST_ID')
        body = {'id': request_id, 'action': action, 'token': token, 'parameters': parameters or {}}
        fingerprint = digest(body)
        key = sha(request_id.encode())[:32]
        folder = self.folder/'requests'
        path, response = folder/(key+'.json'), folder/(key+'.response.json')
        if not path.exists():
            incoming = folder/(key+'.incoming-'+uuid.uuid4().hex)
            try:
                with incoming.open('x', encoding='utf-8') as stream:
                    stream.write(encoded(body))
                    stream.flush()
                    os.fsync(stream.fileno())
                try:
                    os.rename(incoming, path)  # On Windows rename fails if the destination exists.
                except FileExistsError:
                    pass
            finally:
                incoming.unlink(missing_ok=True)
        if json.loads(path.read_text(encoding='utf-8')) != body:
            raise ValueError('PRIVATE_UI_REQUEST_CONFLICT')
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if response.exists():
                value = json.loads(response.read_text(encoding='utf-8'))
                if value['request_sha256'] != fingerprint:
                    raise ValueError('PRIVATE_UI_RESPONSE_IDENTITY')
                return value
            state = self.status()
            if state.get('state') in {'CLOSED', 'FAILED'}:
                raise RuntimeError('PRIVATE_UI_ENDED_WITHOUT_REPLY: '+str(state))
            time.sleep(.05)
        raise RuntimeError('PRIVATE_UI_REQUEST_PENDING: reconcile '+str(path))


def _profile():
    return json.loads(Path(__file__).resolve().parents[1].joinpath('data').joinpath('private-ui-profile.json').read_text(encoding='utf8'))


def _configuration(root):
    path = Path(root)/'config.local.json'
    return json.loads(path.read_text(encoding='utf8')) if path.is_file() else {}


def _relative(value):
    if not isinstance(value, str) or not value: raise BridgeError('PRIVATE_CONTROL_RELATIVE_PATH')
    p = PureWindowsPath(value)
    if not p.parts or p.is_absolute() or p.drive or p.root or '..' in p.parts or any(
            any(c in part for c in '<>:"|?*') or any(ord(c)<32 for c in part) or part.endswith((' ', '.')) or PureWindowsPath(part).is_reserved() for part in p.parts):
        raise BridgeError('PRIVATE_CONTROL_RELATIVE_PATH')
    return Path(*p.parts)


def _enabled(root):
    if _configuration(root).get('native_general_private_ui') is not True:
        raise BridgeError('PRIVATE_CONTROL_AUTHORIZATION_REQUIRED: this task root requires the authorized non-server private-process scope and native_general_private_ui=true')


def run_action(bridge, action, *, session_id, parameters=None, request_id='', token=None):
    parameters = {} if parameters is None else parameters
    profiles = _profile()['modules']
    folder = bridge.destination_path(bridge.root/'work/private-controls'/digest(session_id)[:24])
    controller = folder/'controller.json'
    if not controller.is_file(): raise BridgeError('PRIVATE_CONTROL_SESSION_NOT_FOUND')
    record = json.loads(controller.read_text(encoding='utf8'))
    if record['session_id'] != session_id or record['module'] not in profiles: raise BridgeError('PRIVATE_CONTROL_SESSION_IDENTITY')
    if not (folder/'control').exists():
        if action == 'status':
            state = folder/'open-state.json'
            return {'session_id':session_id,'module':record['module'],'status':json.loads(state.read_text(encoding='utf8')) if state.is_file() else {'state':'PREPARING'},'processes_alive':{}}
        raise BridgeError('PRIVATE_CONTROL_NOT_STARTED')
    client = PrivateControlClient(folder/'control')
    bindings = json.loads((folder/'bindings.json').read_text(encoding='utf8'))
    if action == 'status':
        status = client.status()
        live = {}
        for key in ('helper','application','launcher'):
            info = status.get(key)
            live[key] = bool(info and is_producer_alive(info['pid'], info['start']))
        return {'session_id':session_id,'module':record['module'],'status':status,'processes_alive':live,
            'bindings':{k:{**v,'file':str(folder/'control/files'/v['relative'])}for k,v in bindings['bindings'].items()}}
    request_id = bridge.request_id(request_id)
    if action == 'observe':
        return client.observe(request_id)
    if action == 'close':
        if set(parameters)-{'discard'}: raise BridgeError('PRIVATE_CONTROL_CLOSE_PARAMETERS')
        return client.close(request_id,discard=parameters.get('discard',False))
    if action != 'act': raise BridgeError('PRIVATE_CONTROL_ACTION')
    _enabled(bridge.root)
    if not isinstance(token,str) or not re.fullmatch('[0-9a-f]{32}',token): raise BridgeError('PRIVATE_CONTROL_OBSERVATION_REQUIRED')
    operation = parameters.get('operation')
    if operation not in {'set_text','button','command','set_check','select','pointer','key','capture','tree_items','tree'}: raise BridgeError('PRIVATE_CONTROL_OPERATION')
    params = {k:v for k,v in parameters.items()if k!='operation'}
    if 'file' in params: raise BridgeError('PRIVATE_CONTROL_USE_EXPLICIT_BINDING')
    if 'binding' in params:
        identity = params.pop('binding')
        if identity not in bindings['bindings']: raise BridgeError('PRIVATE_CONTROL_BINDING_NOT_FOUND')
        path = folder/'control/files'/bindings['bindings'][identity]['relative']
        if 'member' in params:
            member = _relative(params.pop('member'))
            if not path.is_dir(): raise BridgeError('PRIVATE_CONTROL_BINDING_NOT_DIRECTORY')
            path = path/member
            # Directory members still stay within the owned bound directory.
            if not path.resolve().is_relative_to((folder/'control/files'/bindings['bindings'][identity]['relative']).resolve()):
                raise BridgeError('PRIVATE_CONTROL_MEMBER_OUTSIDE_BINDING')
            path.parent.mkdir(parents=True,exist_ok=True)
        params['file'] = str(path)
    elif 'member' in params:
        raise BridgeError('PRIVATE_CONTROL_MEMBER_REQUIRES_BINDING')
    return client.request(request_id,operation,token=token,parameters=params)
