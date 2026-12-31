"""Read a native or text MPJ into an ordered, fingerprinted plan."""
from pathlib import Path

from ..drc import frame_unit, read_layer
from ..foundation import BridgeError, file_sha256
from .models import MapPlan, VECTORS


def import_mpj(root, mpj_path):
    source = (root / mpj_path).resolve(strict=True)
    if source.suffix.lower() != '.mpj':
        raise BridgeError('PLAN_MPJ: expected a saved MPJ')
    digest = file_sha256(source)
    raw = source.read_bytes()
    native = None
    # A text interchange project is one ordered layer filename per line,
    # optionally preceded by its layer count.
    lines = []
    if b'\0' not in raw:
        try:
            contents = raw.decode('utf-8-sig')
        except UnicodeDecodeError:
            contents = raw.decode('gbk', errors='replace')
        lines = [line.strip().strip('"') for line in contents.splitlines() if line.strip() and not line.startswith('#')]
        if lines and lines[0].isdigit():
            count = int(lines.pop(0))
            if count != len(lines):
                raise BridgeError('PLAN_MPJ: inconsistent text project layer count')
    if lines and all(Path(line).suffix.lower() in VECTORS | {'.msi'} for line in lines):
        layers = [{'file': str((source.parent / line).resolve(strict=True))} for line in lines]
    else:
        from ..native_project import native_project_info
        native = native_project_info(root, str(source), digest)
        layers = native['layers']
    if file_sha256(source) != digest:
        raise BridgeError('STALE_DURING_PROJECT_READ')
    nodes, bindings, layer_frames = [], [], []
    for index, layer in enumerate(layers, 1):
        path = Path(layer['file'])
        fingerprint = layer['sha256'] if 'sha256' in layer else file_sha256(path)
        identity = f'layer-{index:03}'
        nodes.append({'id': identity, 'op': 'work.copy', 'inputs': [
            {'role': 'layer', 'source_file': str(path), 'expected_sha256': fingerprint}]})
        if path.suffix.lower() in VECTORS:
            bindings.append({'role': 'layer', 'from_node': identity, 'output_key': 'file'})
            layer_frames.append(read_layer({'file': str(path), 'expected_sha256': fingerprint}))
    if not layer_frames:
        raise BridgeError('PLAN_MPJ: no WT, WL or WP layers found')
    frame = layer_frames[0]
    crs = frame.crs.to_string() if frame.crs is not None else 'LOCAL'
    nodes.append({'id': 'audit', 'op': 'drc.audit', 'inputs': bindings})
    nodes.append({'id': 'preview', 'op': 'preview.render',
                  'inputs': [*bindings, {'role': 'drc_report', 'from_node': 'audit', 'output_key': 'report'}]})
    library = (native or {}).get('system_library') or {}
    return MapPlan.model_validate({'plan_id': 'mpj-' + digest[:20], 'description': source.name,
                                   'crs': crs, 'unit': frame_unit(frame.crs) or 'local',
                                   'scale': frame.scale or 1, 'slib_sha256': library.get('expected_manifest_sha256'),
                                   'nodes': nodes}).model_dump(mode='json')
