"""Export redacted MapGIS checkpoint and recomputation evidence bundles."""
from __future__ import annotations

from importlib.metadata import PackageNotFoundError, version
import io
import json
import os
from pathlib import Path
import platform
import re
import struct
import tempfile
from zipfile import BadZipFile, ZIP_DEFLATED, ZipFile

from .foundation import BridgeError, fsync_file, sha
from .plan.fdr_evidence import _plan_members, _read_plan, _request_events
from .plan.fdr_redaction import (
    RedactionPolicy, _DEFAULT_SENSITIVE, _Redactor, _assert_redacted, _is_path,
)
from .plan.files import strict_json_text as json_text


_VERSION = 'mapgis-fdr/v1'
_MODES = {
    'checkpoint_recovery': 'A redacted index for the local checkpoint. Resume requires the original state and verified CAS.',
    'deterministic_recompute': 'A redacted plan and ordered input fingerprints. Recompute requires matching source bytes, backend and coordinate context.',
}
_JSON = {'environment.json', 'plan_state.json', 'drc_report.json', 'inputs.json'}
_PREVIEW = re.compile(r'^previews/preview-\d{3}\.png$')


def _json_bytes(value):
    return (json_text(value) + '\n').encode('utf-8')


def _environment():
    packages = {}
    for name in ('mapgis-mcp', 'mapgis2shp', 'mcp', 'pydantic', 'numpy', 'shapely', 'pyproj', 'pyvips'):
        try:
            packages[name] = version(name)
        except PackageNotFoundError:
            packages[name] = None
    return {'python': platform.python_version(), 'system': platform.system(), 'architecture': platform.machine(),
            'packages': packages}


def _preview_png(path):
    from .visual_preview import _vips
    try:
        image = _vips().Image.new_from_buffer(Path(path).read_bytes(), '')
        # A fresh pixel-only image removes comments, EXIF, ICC and custom chunks.
        raster = _vips().Image.new_from_memory(image.write_to_memory(), image.width, image.height, image.bands, image.format)
        return raster.copy(interpretation=image.interpretation, xres=image.xres, yres=image.yres).pngsave_buffer(strip=True)
    except _vips().Error as exc:
        raise BridgeError('FDR_PREVIEW: a readable PNG is required') from exc


def export_fdr_bundle(root, output_zip, *, mode='checkpoint_recovery', plan_id=None, request_ids=None,
                      drc_report=None, preview_paths=None, redaction=None):
    """Write a portable evidence ZIP. Raw source vectors and native logs stay local."""
    if mode not in _MODES:
        raise BridgeError('FDR_MODE: choose checkpoint_recovery or deterministic_recompute')
    if mode == 'deterministic_recompute' and not plan_id:
        raise BridgeError('FDR_MODE: deterministic_recompute requires a saved plan')
    root, path = Path(root).resolve(), Path(output_zip).resolve()
    policy = RedactionPolicy(**redaction) if isinstance(redaction, dict) else (redaction or RedactionPolicy())
    redactor = _Redactor(policy)
    state, inputs, events = _plan_members(_read_plan(root, plan_id), mode)
    events.extend(_request_events(root, request_ids))
    if isinstance(drc_report, (str, Path)):
        drc_report = json.loads(Path(drc_report).read_text(encoding='utf-8'))
    data = {'environment.json': _environment(), 'plan_state.json': state, 'drc_report.json': drc_report,
            'inputs.json': {'input_bindings': inputs, 'topology': (drc_report or {}).get('files', [])}}
    members = {name: _json_bytes(redactor.redact(value)) for name, value in data.items()}
    members['events.jsonl'] = b''.join(_json_bytes(redactor.redact(event)) for event in events)
    paths = list(preview_paths or [])
    if paths and policy.previews_are_redacted:
        if len(paths) > 999:
            raise BridgeError('FDR_PREVIEW: at most 999 preview files')
        members.update({f'previews/preview-{i:03}.png': _preview_png(file) for i, file in enumerate(paths, 1)})
    manifest = {
        'schema_version': _VERSION, 'mode': mode, 'reproducibility': _MODES[mode],
        'redaction': {'hide_paths': policy.hide_paths, 'path_placeholders': len(redactor.path_ids),
                      'translate_coordinates': policy.translate_coordinates, 'translated_groups': redactor.translated,
                      'masked_fields': sorted(policy.fields), 'preview_pixels_attested': policy.previews_are_redacted,
                      'omitted_unattested_previews': len(paths) if not policy.previews_are_redacted else 0},
        'members': {name: {'sha256': sha(value), 'bytes': len(value)}
                    for name, value in members.items()},
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(prefix='.fdr-', suffix='.zip', dir=path.parent)
    os.close(fd)
    temporary = Path(temp)
    try:
        with ZipFile(temporary, 'w', compression=ZIP_DEFLATED) as bundle:
            for name, content in {'manifest.json': _json_bytes(manifest), **members}.items():
                bundle.writestr(name, content)
        result = verify_fdr_bundle(temporary)
        fsync_file(temporary)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
    return result | {'path': str(path), 'manifest': manifest}


def _check_png(raw):
    if not raw.startswith(b'\x89PNG\r\n\x1a\n'):
        return False
    start = 8
    allowed = {b'IHDR', b'PLTE', b'IDAT', b'IEND', b'pHYs', b'tRNS', b'bKGD', b'sRGB', b'gAMA', b'cHRM'}
    while start + 12 <= len(raw):
        size, kind = struct.unpack_from('>I4s', raw, start)
        start += 12 + size
        if kind not in allowed or start > len(raw):
            return False
        if kind == b'IEND':
            return size == 0 and start == len(raw)
    return False


def _read_manifest(bundle):
    names = bundle.namelist()
    required = _JSON | {'manifest.json', 'events.jsonl'}
    if len(set(names)) != len(names) or not required <= set(names):
        raise BridgeError('FDR_INTEGRITY: missing or duplicate members')
    if any(name not in required and not _PREVIEW.fullmatch(name) for name in names):
        raise BridgeError('FDR_INTEGRITY: unexpected archive member')
    if any(info.file_size > 100_000_000 for info in bundle.infolist()):
        raise BridgeError('FDR_INTEGRITY: member byte limit exceeded')
    manifest = json.loads(bundle.read('manifest.json'))
    mode, rules = manifest['mode'], manifest['redaction']
    files = manifest['members']
    if (manifest['schema_version'] != _VERSION or mode not in _MODES or
            manifest['reproducibility'] != _MODES[mode] or set(files) != set(names) - {'manifest.json'} or
            type(rules['hide_paths']) is not bool or type(rules['translate_coordinates']) is not bool or
            type(rules['preview_pixels_attested']) is not bool or
            not _DEFAULT_SENSITIVE <= set(rules['masked_fields']) or
            _is_path(json.dumps(manifest))):
        raise BridgeError('FDR_INTEGRITY: invalid manifest contract')
    return mode, rules, files


def _verify_member(name, raw, mode, rules):
    if name in _JSON:
        parsed = json.loads(raw)
        _assert_redacted(parsed, rules)
        if name == 'plan_state.json':
            if mode == 'checkpoint_recovery' and parsed is not None and (
                    not isinstance(parsed, dict) or 'spec' in parsed or
                    not {'publisher_epoch', 'completed', 'status'} <= parsed.keys()):
                raise BridgeError('FDR_MODE: invalid checkpoint state')
            if mode == 'deterministic_recompute' and (
                    not isinstance(parsed, dict) or 'completed' in parsed or
                    not {'spec', 'required_backends_and_inputs'} <= parsed.keys()):
                raise BridgeError('FDR_MODE: invalid recomputation state')
    elif name == 'events.jsonl':
        for line in io.BytesIO(raw):
            _assert_redacted(json.loads(line), rules)
    elif not rules['preview_pixels_attested'] or not _check_png(raw):
        raise BridgeError('FDR_LEAK: preview does not match its redaction contract')


def verify_fdr_bundle(zip_path):
    """Validate mode, member shape, digests, and declared structured redaction."""
    try:
        with ZipFile(zip_path) as bundle:
            mode, rules, files = _read_manifest(bundle)
            for name, item in files.items():
                raw = bundle.read(name)
                if sha(raw) != item['sha256'] or len(raw) != item['bytes']:
                    raise BridgeError('FDR_INTEGRITY: member fingerprint mismatch')
                _verify_member(name, raw, mode, rules)
    except (BadZipFile, OSError, UnicodeError, KeyError, TypeError, ValueError, RuntimeError) as exc:
        if isinstance(exc, BridgeError):
            raise
        raise BridgeError('FDR_INTEGRITY: invalid ZIP, JSON, or manifest') from exc
    return {'verified': True, 'mode': mode, 'member_count': len(files) + 1,
            'structured_redaction_checked': True, 'preview_pixels_attested': rules['preview_pixels_attested']}
