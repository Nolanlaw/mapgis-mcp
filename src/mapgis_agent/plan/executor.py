"""Built-in node operations and dispatch to a lazily bound project runner."""
from dataclasses import replace
import os
from pathlib import Path
import shutil

from ..crs_contract import read_crs_sidecar, sidecar_path
from ..foundation import BridgeError, atomic_write_json
from .files import _basename, _digest, _read_json
from .models import AUDIT_OPS, BUILTINS


def _copy(item, ctx, params):
    path = ctx.directory / _basename(params.pop('name', item.path.name))
    if params:
        raise BridgeError('PLAN_PARAMETERS: work.copy accepts only a basename')
    sc_src, sc_target = sidecar_path(item.path), sidecar_path(path)
    if path.resolve() != path or sc_target.resolve() != sc_target or not path.is_relative_to(ctx.root):
        raise BridgeError('PLAN_OUTPUT_PATH: copy must be project-owned')
    shutil.copyfile(item.path, path)
    if sc_src.is_file():
        if path.name == item.path.name:
            shutil.copyfile(sc_src, sc_target)
        else:
            contract, _ = read_crs_sidecar(item.path)
            contract['file_name'] = path.name
            atomic_write_json(sc_target, contract)
    elif item.sidecar_sha256 is not None or os.path.lexists(sc_target):
        raise BridgeError('PLAN_OUTPUT_CHANGED: unexpected or missing CRS sidecar')
    return {'file': path}


def _audit(inputs, ctx, params):
    from ..drc import run_drc_audit

    bound = [{'file': str(item.path), 'expected_sha256': item.sha256, 'role': item.role} for item in inputs]
    unbound = {'before_files', 'label_files', 'slib_path', 'rules_path', 'root'}.intersection(params)
    if unbound:
        raise BridgeError('PLAN_UNBOUND_READ: DRC files must be bound through input roles')
    layers = [value for value, item in zip(bound, inputs, strict=True) if item.role not in {'before', 'slib', 'rules'}]
    before = [value for value, item in zip(bound, inputs, strict=True) if item.role == 'before']
    if before:
        params.setdefault('before_files', before)
    slib = next((item for item in inputs if item.role == 'slib'), None)
    if slib is not None:
        if ctx.plan.slib_sha256 is not None and slib.sha256 != ctx.plan.slib_sha256:
            raise BridgeError('STALE_SOURCE: Slib fingerprint differs from the plan')
        params.setdefault('slib_path', str(slib.path))
    if rules := next((item for item in inputs if item.role == 'rules'), None):
        params['rules_path'] = str(rules.path)
    params.setdefault('reference_crs', ctx.plan.crs)
    params.setdefault('unit', ctx.plan.unit)
    params.setdefault('scale', ctx.plan.scale)
    params.setdefault('root', ctx.root)
    return {'report': run_drc_audit(layers, **params)}


def _preview(inputs, ctx, params):
    from ..visual_preview import render_overview

    data = [{'file': str(item.path), 'expected_sha256': item.sha256}
            for item in inputs if item.role != 'drc_report']
    reports = [item.path for item in inputs if item.role == 'drc_report']
    if reports:
        params.setdefault('drc_report', _read_json(reports[0]))
    image = ctx.directory / _basename(params.pop('name', 'preview.png'))
    receipt = render_overview(data, image, **params)
    receipt['path'] = image.name
    return {'preview': image, 'report': receipt}


def _patch(node, inputs, ctx, params):
    from ..core import Bridge

    report = next((item for item in inputs if item.role == 'patch_plan'), None)
    vector = next((item for item in inputs if item.role != 'patch_plan'), None)
    if vector is None:
        raise BridgeError('PLAN_INPUTS: file.patch requires a bound native vector')
    bridge = Bridge(ctx.root)
    identity = 'mp-' + _digest((ctx.plan.plan_id, node.id, ctx.cache_key))[:45]
    if report is not None:
        patch = _read_json(report.path)
        if patch['expected_sha256'] != vector.sha256:
            raise BridgeError('STALE_SOURCE: label report is bound to a different WT')
        if not patch['patch_plan']:
            return {'file': vector.path, 'report': {'source_sha256': vector.sha256, 'updates': 0}}
        if len(patch['patch_plan']) != 1 or patch['patch_plan'][0]['operation'] != 'point.move' or params:
            raise BridgeError('PLAN_PARAMETERS: unsupported native label patch')
        from ..native_backend import prepare_native_operation
        prepare_native_operation(bridge, 'point.move', str(vector.path), vector.sha256,
                                 patch['patch_plan'][0]['parameters'], identity)
    else:
        bridge.prepare(str(vector.path), vector.sha256, request_id=identity, **params)
    receipt = bridge.apply(identity, ctx.publisher_epoch)
    return {'file': Path(receipt['output']), 'report': receipt}


def execute(node, inputs, ctx, get_runner):
    params = node.params.copy()
    if node.op in AUDIT_OPS:
        # This switch belongs to the plan, not the audit or MCP tool schema.
        params.pop('allow_audit_failure', None)
    if node.op == 'work.copy' and len(inputs) == 1:
        return _copy(inputs[0], ctx, params)
    if node.op == 'drc.audit':
        return _audit(inputs, ctx, params)
    if node.op == 'mapgis_audit_check':
        node = node.model_copy(update={'params': params})
        inputs = [replace(item, role='files') if item.role in {'layer', 'file'} else item for item in inputs]
    if node.op == 'labels.place' and len(inputs) == 1:
        from ..label_placement import place_labels
        params.setdefault('seed', ctx.plan.seed)
        report = place_labels(inputs[0].path, inputs[0].sha256, **params)
        report.pop('runtime_ms')  # Timing is not part of the editable result.
        return {'report': report}
    if node.op == 'preview.render':
        return _preview(inputs, ctx, params)
    if node.op == 'native.inspect' and len(inputs) == 1:
        from ..native_backend import native_file_info
        return {'report': native_file_info(ctx.root, str(inputs[0].path), inputs[0].sha256)}
    if node.op == 'file.patch':
        return _patch(node, inputs, ctx, params)
    if node.op in BUILTINS:
        raise BridgeError(f'PLAN_INPUTS: invalid bindings for {node.op}')
    return get_runner().run_plan_node(node, inputs, ctx)
