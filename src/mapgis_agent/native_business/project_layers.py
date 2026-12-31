"""Freeze MPJ dependencies and compare raw drawing scales and effective CRSs."""
from __future__ import annotations

import io
import json
import math
import os
from pathlib import Path
import shutil

from pymapgis.reader import _read_crs
from pyproj import CRS

from ..foundation import BridgeError, file_sha, sha
from ..io.crs_sidecar import rebuild_crs_sidecar_for_output, sidecar_path, write_crs_sidecar
from ..native_backend import KINDS
from ..snapshot import read_snapshot


def vector_frame(snapshot):
    # The header scale maps raw plotting units to the reader's coordinate units.
    # Modern unscaled drawings keep their entire CRS in the validated sidecar.
    _, factor = _read_crs(io.BytesIO(snapshot.blob))
    return snapshot.effective_crs or None, factor


def _msi_companion(path, digest):
    companion = path.with_name(path.name + '.json')
    if not companion.is_file():
        return None, None
    raw = companion.read_bytes()
    witness = json.loads(raw)
    if witness.get('native_sha256') != digest:
        raise BridgeError('MSI_SIDECAR_MISMATCH')
    raster = witness.get('raster', {})
    frame = raster.get('crs_wkt') or raster.get('gcp_crs_wkt')
    return {'file': str(companion), 'sha256': sha(raw)}, frame


def companion_source(layer):
    """For unchanged filenames, bind and copy the original companion verbatim."""
    path = Path(layer['file'])
    if layer['kind'] == 11:
        return _msi_companion(path, layer['sha256'])[0]
    if os.path.lexists(sidecar_path(path)):
        snapshot = read_snapshot(path, expected_sha256=layer['sha256'])
        return {'file': str(sidecar_path(path)), 'sha256': snapshot.sidecar_sha256}
    return None


def project_layer(file, digest, sources):
    path = Path(file).resolve(strict=True)
    sources.append({'file': str(path), 'sha256': digest})
    member = {'file': str(path), 'sha256': digest, 'suffix': path.suffix.lower()}
    if member['suffix'] == '.msi':
        if file_sha(path) != digest:
            raise BridgeError('STALE_SOURCE')
        companion, crs = _msi_companion(path, digest)
        if companion:
            sources.append(companion)
            member['sidecar'] = companion
        return dict(member, kind=11, active=1, frame=(crs, 1.0))

    snapshot = read_snapshot(path, expected_sha256=digest)
    companion = str(sidecar_path(path))
    if snapshot.sidecar_sha256 is not None:
        sources.append({'file': companion, 'sha256': snapshot.sidecar_sha256})
        member['crs_contract'] = snapshot.crs_contract
    else:
        sources.append({'file': companion, 'must_be_absent': True})
    return dict(member, kind=KINDS[snapshot.shape_type], active=len(snapshot.ids),
                frame=vector_frame(snapshot))


def copy_layer(member, target):
    shutil.copyfile(member['file'], target)
    if file_sha(target) != member['sha256']:
        raise BridgeError('STALE_SOURCE')
    if 'crs_contract' in member:
        contract = rebuild_crs_sidecar_for_output(member['crs_contract'], target, member['sha256'])
        write_crs_sidecar(target, contract)
    elif 'sidecar' in member:
        side = member['sidecar']
        destination = target.with_name(target.name + '.json')
        shutil.copyfile(side['file'], destination)
        if file_sha(destination) != side['sha256']:
            raise BridgeError('STALE_SOURCE')


def remove_staged_layer(member, folder):
    target = folder / member['name']
    target.unlink()
    if 'crs_contract' in member:
        sidecar_path(target).unlink()
    elif 'sidecar' in member:
        target.with_name(target.name + '.json').unlink()


def _replace_layer(member, replacement, sources):
    if not isinstance(replacement, dict) or set(replacement) != {'file', 'expected_sha256'}:
        raise BridgeError('PROJECT_REPLACEMENT')
    if member['kind'] == 11 and Path(replacement['file']).suffix.lower() != '.msi':
        raise BridgeError('PROJECT_REPLACEMENT_KIND')
    updated = project_layer(replacement['file'], replacement['expected_sha256'], sources)
    if updated['kind'] != member['kind']:
        raise BridgeError('PROJECT_REPLACEMENT_KIND')
    old, old_factor = member['frame']
    new, new_factor = updated['frame']
    if (old_factor != new_factor or bool(old) != bool(new)
            or old and not CRS.from_user_input(old).equals(CRS.from_user_input(new))):
        raise BridgeError('PROJECT_REPLACEMENT_COORDINATE_FRAME')
    return dict(updated, name=member['name'], state=member['state'], display_limits=member['display_limits'])


def _display_choice(member, choice, index, current):
    state=choice.get('state',member['state'])
    if type(state) is not int or not 0<=state<=3 or member['kind']==11 and state>1:
        raise BridgeError('PROJECT_NATIVE_STATE')
    if state==3:
        if member['kind'] in current:raise BridgeError('PROJECT_CURRENT_LAYER_CONFLICT')
        current.add(member['kind'])
    limits=choice.get('display_limits',member['display_limits'])
    if (not isinstance(limits,list) or len(limits)!=2
            or any(type(v) not in (int,float) or not math.isfinite(v) for v in limits)
            or limits[1]>0 and limits[0]>limits[1]):
        raise BridgeError('PROJECT_DISPLAY_LIMITS: finite [minimum,maximum] native drawing scales; maximum <=0 is unbounded')
    return {**member, 'source_index': index, 'state': state, 'display_limits': limits}


def edit_plan(originals, layers, sources):
    """Keep every original source bound, even when removed or replaced."""
    members = []
    for index, item in enumerate(originals, 1):
        layer = project_layer(item['file'], item['sha256'], sources)
        if layer['kind'] != item['kind']:
            raise BridgeError('PROJECT_REPLACEMENT_KIND')
        members.append(dict(layer, name=f"input-{index:03d}{layer['suffix']}",
                            state=item['state'], display_limits=item['display_limits']))
    choices, seen, current = [], set(), set()
    for position, choice in enumerate(layers, 1):
        if not isinstance(choice, dict):
            raise BridgeError('PROJECT_LAYER_PARAMETERS')
        if 'source_index' in choice:
            index = choice['source_index']
            if (set(choice) - {'source_index', 'state', 'display_limits', 'replacement'}
                    or type(index) is not int or not 1 <= index <= len(originals) or index in seen):
                raise BridgeError('PROJECT_SOURCE_INDEX')
            seen.add(index)
            member = members[index - 1]
            if 'replacement' in choice:
                member = _replace_layer(member, choice['replacement'], sources)
                members[index - 1] = member
        else:
            if (set(choice) - {'file', 'expected_sha256', 'state', 'display_limits'}
                    or not {'file', 'expected_sha256'} <= set(choice)):
                raise BridgeError('PROJECT_LAYER_PARAMETERS')
            index = 0
            member = project_layer(choice['file'], choice['expected_sha256'], sources)
            member.update(name=f"new-{position:03d}{member['suffix']}", state=1, display_limits=[0, 0])
            members.append(member)
        choices.append(_display_choice(member, choice, index, current))
    return members, choices
