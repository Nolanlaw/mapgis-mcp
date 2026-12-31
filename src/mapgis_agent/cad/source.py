"""Read DXF inventory and verify all bound companion files."""

import json
import re
from collections import Counter
from pathlib import Path

import ezdxf

from ..foundation import BridgeError, file_sha
from .layout import _layout
from .models import KINDS, UNITS


def _members(path):
    if path.suffix.lower() != '.dxf':
        raise BridgeError('DXF_REQUIRED: DWG needs a separately verified converter')
    result = {path.name: file_sha(path)}
    sidecar = path.with_name(path.name + '.json')
    if sidecar.is_file():
        result[sidecar.name] = file_sha(sidecar)
        value = json.loads(sidecar.read_text(encoding='utf8'))
        snapshots = value.get('native_snapshots', []) if value.get('schema') == 'mapgis-agent/dxf/1' else []
        if not isinstance(snapshots, list) or len(snapshots) > 100:
            raise BridgeError('DXF_SNAPSHOT_MANIFEST')
        for snapshot in snapshots:
            name = snapshot.get('name', '')
            if not re.fullmatch(r'source-\d{4}\.(wt|wl|wp)', name):
                raise BridgeError('DXF_SNAPSHOT_NAME')
            member = path.parent / name
            if not member.is_file() or member.is_symlink() or file_sha(member) != snapshot['sha256']:
                raise BridgeError('DXF_SNAPSHOT_CHANGED')
            result[name] = snapshot['sha256']
    return result


def _document(path):
    try:
        doc = ezdxf.readfile(path)
    except (ezdxf.DXFError, UnicodeError) as exc:
        raise BridgeError('DXF_READ_FAILED: no in-place recovery or repair was performed') from exc
    if len(doc.modelspace()) > 200000:
        raise BridgeError('DXF_ENTITY_LIMIT: select a smaller drawing')
    return doc


def dxf_source_info(file, expected_sha256=None, layout='Model'):
    path = Path(file).resolve(strict=True)
    members = _members(path)
    if expected_sha256 is not None and members[path.name] != expected_sha256:
        raise BridgeError('STALE_SOURCE')
    doc = _document(path)
    layers = {}
    counts = Counter()
    unsupported = Counter()
    selected_layout = _layout(doc, layout)
    for e in selected_layout:
        kind = e.dxftype()
        counts[kind] += 1
        layers.setdefault(e.dxf.layer, Counter())[kind] += 1
        if kind not in KINDS:
            unsupported[kind] += 1
    if _members(path) != members:
        raise BridgeError('STALE_SOURCE')
    return {
        'file': str(path),
        'source_sha256': members[path.name],
        'members': members,
        'dxf_version': doc.dxfversion,
        'units_code': doc.units,
        'units': next((k for k, v in UNITS.items() if v[0] == doc.units), 'OTHER_EXPLICIT_UNIT_REQUIRED'),
        'entities_by_type': dict(sorted(counts.items())),
        'layers': [
            {'name': k, 'entities_by_type': dict(sorted(v.items()))} for k, v in sorted(layers.items())
        ],
        'unsupported_modelspace_entities': dict(unsupported) if selected_layout.name == 'Model' else None,
        'unsupported_selected_layout_entities': dict(unsupported),
        'paper_layouts': [v.name for v in doc.layouts if v.name != 'Model'],
        'selected_layout': {
            'name': selected_layout.name,
            'is_modelspace': selected_layout.name == 'Model',
            'coordinate_units': 'documentINSUNITS checked on modelspace import; paper drawing units require explicit caller confirmation',
        },
        'block_definitions': [
            {'name': b.name, 'entities': len(b), 'flags': b.block.dxf.flags}
            for b in doc.blocks
            if not b.name.startswith(('*Model_Space', '*Paper_Space'))
        ],
        'backend': 'ezdxf1.4.5; raw layout/root-entity inventory; explicit prepare expansion uses copied WCS leaves; no external XREF/image loading, DWG conversion or guessed georeference',
        'source_preserved': True,
    }
