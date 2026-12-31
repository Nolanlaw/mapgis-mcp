"""Ordered cache keys, CAS verification, sealing and sidecar-aware materialization."""
from __future__ import annotations

from dataclasses import replace
import os
from pathlib import Path

from ..crs_contract import read_crs_sidecar, sidecar_path
from ..foundation import BridgeError, file_sha256
from ..object_store import ContentAddressedStore
from ..operations import _BY_ID
from .files import _basename, _digest, _members, _read_json, _write_json
from .models import BACKEND_VERSION, BUILTINS, PlanNode, ResolvedInput


def compute_cache_key(node, resolved_inputs, plan_ctx) -> str:
    if not isinstance(node, PlanNode):
        node = PlanNode.model_validate(node)
    context = plan_ctx if isinstance(plan_ctx, dict) else plan_ctx.model_dump(mode='json')
    ordered = []
    for index, item in enumerate(resolved_inputs):
        if isinstance(item, ResolvedInput):
            role, digest, output_key = item.role, item.sha256, item.output_key
            sidecar_sha256 = item.sidecar_sha256
        else:
            role = item.get('role', node.inputs[index].role if index < len(node.inputs) else None)
            digest = item['sha256']
            output_key = item.get('output_key', node.inputs[index].output_key if index < len(node.inputs) else None)
            sidecar_sha256 = item.get('sidecar_sha256')
        binding = (index, role, digest, output_key)
        ordered.append(binding if sidecar_sha256 is None else (*binding, sidecar_sha256))
    return _digest({'inputs': ordered, 'op': node.op, 'params': node.params,
                    **{k: context.get(k) for k in ('crs', 'unit', 'scale', 'slib_sha256', 'seed')},
                    'backend_version': context.get('backend_version', BACKEND_VERSION)})


class PlanCache:
    """All plan and node paths are copies. Only sealed object digests may be reused."""

    def __init__(self, directory):
        self.store = ContentAddressedStore(directory / 'objects')

    def _objects_valid(self, outputs, checked=None):
        if not isinstance(outputs, dict) or not outputs:
            return False
        checked = {} if checked is None else checked
        for obj in outputs.values():
            try:
                for member in _members(obj):
                    digest, size = member['sha256'], member['bytes']
                    identity = (digest, size)
                    if identity not in checked:
                        path = self.store.path_for(digest)
                        checked[identity] = (path.resolve() == path and path.is_file()
                                             and path.stat().st_size == size and file_sha256(path) == digest)
                    if not checked[identity]:
                        return False
            except (KeyError, OSError, TypeError, ValueError):
                return False
        return True

    def _unpublished(self, node, outputs):
        """Older prepare nodes could cache just a receipt before the file was committed."""
        if node.op in BUILTINS or outputs.keys() != {'report'}:
            return False
        tool = _BY_ID.get(node.op, {}).get('execution', {}).get('tool', node.op)
        if not tool.startswith('mapgis_prepare_') or outputs['report'].get('name') != 'report.json':
            return False
        report = _read_json(self.store.path_for(outputs['report']['sha256']))
        return isinstance(report, dict) and 'state' in report

    def _materialize(self, obj, folder):
        folder.mkdir(parents=True, exist_ok=True)
        target = folder / _basename(obj['name'])
        sc_target = sidecar_path(target)
        if 'sidecar' not in obj and os.path.lexists(sc_target):
            raise BridgeError('PLAN_OUTPUT_CHANGED: unexpected CRS sidecar')
        for member in _members(obj):
            path = folder / _basename(member['name'])
            if path.resolve() != path or (member is not obj and path != sc_target):
                raise BridgeError('PLAN_PATH: materialized data must be project-local with an adjacent CRS sidecar')
            if os.path.lexists(path):
                if (not path.is_file() or path.stat().st_size != member['bytes']
                        or file_sha256(path) != member['sha256']):
                    raise BridgeError('PLAN_OUTPUT_CHANGED: a previously materialized copy changed')
            else:
                self.store.copy_to(member['sha256'], path, expected_size=member['bytes'])
        return target

    def _resolve_metadata(self, node, state) -> tuple[list[ResolvedInput], list[dict]]:
        resolved, objects = [], []
        for item in node.inputs:
            outputs = state['completed'][item.from_node]['outputs'] if item.from_node else None
            obj = state['sources'][item.source_file] if outputs is None else outputs.get(item.output_key)
            if obj is None:
                raise BridgeError(f'PLAN_OUTPUT_KEY: {item.from_node}.{item.output_key} is missing')
            if item.expected_sha256 is not None and obj['sha256'] != item.expected_sha256:
                raise BridgeError('STALE_SOURCE: resolved input differs from its bound fingerprint')
            resolved.append(ResolvedInput(item.role, obj['sha256'], item.output_key,
                                          sidecar_sha256=obj.get('sidecar', {}).get('sha256')))
            objects.append(obj)
        return resolved, objects

    def _resolve(self, node, metadata, directory):
        resolved = []
        for index, (item, obj) in enumerate(zip(*metadata, strict=True)):
            fingerprint = (item.sha256 if item.sidecar_sha256 is None
                           else _digest((item.sha256, item.sidecar_sha256)))
            path = self._materialize(obj, directory / 'inputs' / node.id / str(index) / fingerprint[:16])
            resolved.append(replace(item, path=path))
        return resolved

    def _visible(self, folder, node, key, outputs):
        base = folder / 'outputs' / node.id / key
        return {name: str(self._materialize(obj, base / _basename(name))) for name, obj in outputs.items()}

    def _install(self, node, data, context, *, supersedes_preview=False):
        if not isinstance(data, dict):
            raise BridgeError('PLAN_RESULT: executor must return a mapping of outputs')
        outputs = {}
        for role, value in data.items():
            _basename(role)
            if isinstance(value, Path):
                path = value.resolve(strict=True)
                if not path.is_relative_to(context.root):
                    raise BridgeError('PLAN_OUTPUT_PATH: executor outputs must be project-owned')
            else:
                # Preserve the previous PREPARED report at its original path.
                name = 'report-applied.json' if supersedes_preview and role == 'report' else role + '.json'
                path = context.directory / name
                _write_json(path, value)
            obj = self.store.put(path)
            outputs[role] = {'name': _basename(path.name), 'sha256': obj.digest, 'bytes': obj.size}
            if isinstance(value, Path) and os.path.lexists(sc := sidecar_path(path)):
                if sc.resolve() != sc or not sc.is_file() or not sc.is_relative_to(context.root):
                    raise BridgeError('PLAN_OUTPUT_PATH: CRS sidecar must be a project-owned file')
                sidecar_sha = file_sha256(sc)
                declared = read_crs_sidecar(path)
                if declared is None or declared[0]['file_sha256'] != obj.digest:
                    raise BridgeError('PLAN_OUTPUT_CHANGED: CRS binding changed during installation')
                sc_obj = self.store.put(sc, expected_digest=sidecar_sha)
                outputs[role]['sidecar'] = {'name': _basename(sc.name), 'sha256': sc_obj.digest, 'bytes': sc_obj.size}
        if not outputs:
            raise BridgeError(f'PLAN_RESULT: no outputs from {node.id}')
        # Bridge binds both presence and absence of the companion. A valid CRS
        # document can still differ from the one committed with the patch.
        receipt = data.get('report')
        if isinstance(receipt, dict) and receipt.get('kind') == 'PATCH' and 'source_sidecar_sha256' in receipt:
            vector = outputs.get('file', {})
            if (vector.get('sha256') != receipt['candidate_sha256']
                    or vector.get('sidecar', {}).get('sha256') != receipt.get('sidecar_sha256')):
                raise BridgeError('PLAN_OUTPUT_CHANGED: patch or CRS sidecar differs from its receipt')
        return outputs
