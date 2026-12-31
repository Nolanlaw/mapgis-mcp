"""Per-project lazy dispatch with strict validation before any execution."""
from __future__ import annotations

import asyncio
from collections import OrderedDict
from copy import deepcopy
from hashlib import sha256
from itertools import islice
from pathlib import Path
from threading import Lock

from jsonschema import Draft202012Validator
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.server.fastmcp.tools.base import Tool

from ..operations import add_operation_schema, describe_operation, resolve_operation_execution
from ..response_codec import compact_json_bytes
from ..transport.primitives import bridge_error, json_text, sha
from .bindings import ToolContext, bind_family
from .schemas import input_schema, internal_manifest, tool_spec


_validators: OrderedDict[tuple[str, bytes], tuple[frozenset[str], Draft202012Validator]] = OrderedDict()
_validator_lock = Lock()


def _validate(tool: Tool, arguments: dict) -> None:
    schema = tool.parameters
    key = (tool.name, sha256(compact_json_bytes(schema)).digest())
    with _validator_lock:
        cached = _validators.get(key)
        if cached is None:
            # A validator reused across projects must never follow subsequent
            # mutations of the schema on the first server that used it.
            cached = frozenset(schema.get('properties', {})), Draft202012Validator(deepcopy(schema))
            _validators[key] = cached
            if len(_validators) > 512:
                _validators.popitem(last=False)
        else:
            _validators.move_to_end(key)
    properties, validator = cached
    if not isinstance(arguments, dict) or not arguments.keys() <= properties or not validator.is_valid(arguments):
        raise bridge_error('INVALID_TOOL_ARGUMENTS: ' + _argument_problems(arguments, properties, validator))


def _argument_problems(arguments, properties, validator):
    """Name what to correct. Input values are not repeated."""
    if not isinstance(arguments, dict):
        return 'expected an object'
    problems = [f'{key} is not a known argument' for key in arguments if key not in properties]
    for error in islice(validator.iter_errors(arguments), 5):
        path = '.'.join(map(str, error.absolute_path))
        prefix = f'{path}.' if path else ''
        if error.validator == 'required':
            problems += [f'{prefix}{key} is required' for key in error.validator_value if key not in error.instance]
        elif error.validator == 'additionalProperties':
            known = error.schema.get('properties', {})
            problems += [f'{prefix}{key} is not a known argument' for key in error.instance if key not in known]
        else:
            rule = f': {error.validator_value}' if error.validator in (
                'type', 'enum', 'const', 'minimum', 'maximum', 'minLength', 'minItems', 'maxItems', 'pattern') else ''
            problems.append(f"{path or 'arguments'} does not satisfy {error.validator}{rule}"[:200])
    return '; '.join(dict.fromkeys(problems[:6]))


class _Operations(ToolContext):
    def __init__(self, legacy: FastMCP | None, root: Path, bridge=None):
        super().__init__(root, bridge)
        self.legacy = legacy
        self.tools: dict[str, Tool] = {}
        if legacy is not None:
            # Existing consumers enumerate the complete routing table in legacy mode.
            self.tools.update((tool.name, tool) for tool in legacy._tool_manager.list_tools())
            for family in dict.fromkeys(row['family'] for row in internal_manifest().values()):
                self.tools.update(bind_family(family, self))

    def describe(self, op_id: str, surface: str) -> dict:
        detail = describe_operation(self.root, op_id)
        if not detail['executable_by_mcp']:
            return detail | {'execution_status': 'HOST_OBSERVATION_REQUIRED'}
        schema = input_schema(detail['execution']['tool'])
        if schema is None:
            return detail | {'executable_by_mcp': False, 'execution_status': 'MCP_TOOL_NOT_LOADED'}
        add_operation_schema(detail, deepcopy(schema))
        if surface != 'legacy':
            detail['execute_via'] = {'tool': 'mapgis_execute', 'op_id': op_id}
        return detail | {'execution_status': 'MCP_TOOL_AVAILABLE'}

    def _route(self, op_id: str) -> tuple[Tool, dict]:
        if op_id.startswith('mapgis_'):
            name, defaults = op_id, {}
        else:
            detail, execution, defaults = resolve_operation_execution(self.root, op_id)
            if not detail['executable_by_mcp']:
                raise bridge_error('HOST_OBSERVATION_REQUIRED')
            name = execution['tool']
        with self._lock:
            if name not in self.tools:
                spec = tool_spec(name)
                if spec is None or self.legacy is not None:
                    raise bridge_error('UNKNOWN_TOOL')
                self.tools.update(bind_family(spec['family'], self))
            return self.tools[name], defaults

    def plan(self, op_id: str, arguments: dict, request_id: str | None = None,
             *, read_only: bool = False) -> tuple[Tool, dict]:
        tool, defaults = self._route(op_id)
        return tool, self._bind(tool, defaults, arguments, request_id, read_only=read_only)

    @staticmethod
    def _bind(tool: Tool, defaults: dict, arguments: dict, request_id: str | None,
              *, read_only: bool = False) -> dict:
        bound = dict(arguments)
        for key, value in defaults.items():
            if bound.setdefault(key, value) != value:
                raise bridge_error('INVALID_TOOL_ARGUMENTS: operation selector conflicts with catalog ID')
        if read_only and not tool.annotations.readOnlyHint:
            raise bridge_error('INVALID_TOOL_ARGUMENTS: use execute for a state-changing operation')
        if request_id is not None and 'request_id' in tool.parameters.get('properties', {}):
            if bound.setdefault('request_id', request_id) != request_id:
                raise bridge_error('REQUEST_ID_CONFLICT')
        if tool.name == 'mapgis_apply_patch' and bound.get('expected_epoch') is None:
            raise bridge_error('PUBLISHER_EPOCH_REQUIRED')
        _validate(tool, bound)
        return bound

    @staticmethod
    def run(tool: Tool, arguments: dict) -> dict:
        try:
            return asyncio.run(tool.run(arguments))
        except ToolError as exc:
            if exc.__cause__ is None:
                raise
            raise exc.__cause__ from None

    async def invoke(self, name: str, arguments: dict) -> dict:
        def run():
            return self.run(*self.plan(name, arguments))
        return await asyncio.to_thread(run)

    def run_plan_node(self, node, inputs, context):
        tool, defaults = self._route(node.op)
        schema = tool.parameters.get('properties', {})
        args = node.params.copy()
        groups = {}
        for item in inputs:
            groups.setdefault(item.role, []).append(item)
        for role, values in groups.items():
            if role in args:
                raise bridge_error('PLAN_INPUTS: a parameter would override a bound input role')
            field = schema.get(role, {})
            if field.get('type') == 'array':
                item_schema = field.get('items', {})
                args[role] = ([{'file': str(v.path), 'expected_sha256': v.sha256} for v in values]
                              if '$ref' in item_schema or item_schema.get('type') == 'object'
                              else [str(v.path) for v in values])
            elif len(values) == 1:
                args[role] = str(values[0].path)
            else:
                raise bridge_error('PLAN_INPUTS: only array arguments accept repeated roles')
        for input_name, hash_name in (('file', 'expected_sha256'), ('source', 'expected_sha256'),
                                      ('before', 'before_sha256'), ('after', 'after_sha256')):
            if input_name in groups and hash_name in schema:
                digest = groups[input_name][0].sha256
                if args.setdefault(hash_name, digest) != digest:
                    raise bridge_error('STALE_SOURCE')
        if 'expected_epoch' in schema:
            if args.setdefault('expected_epoch', context.publisher_epoch) != context.publisher_epoch:
                raise bridge_error('STALE_PUBLISHER_EPOCH')
        identity = 'mp-' + sha(json_text((context.plan.plan_id, node.id, context.cache_key)).encode('utf8'))[:45]
        result = self.run(tool, self._bind(tool, defaults, args, identity))
        prepared = result.get('state') == 'PREPARED'
        if prepared:
            request_id = result.get('request_id') or result.get('id')
            if not request_id:
                raise bridge_error('PLAN_RESULT: prepared node returned no request identifier')
            result = self.bridge.apply(request_id, context.publisher_epoch)
        # Direct raster exports have no ledger state. Transactional outputs require a commit.
        expects_file = tool.name.startswith('mapgis_prepare_') and ('state' in result or 'output' in result)
        if prepared or expects_file or ('state' in result and 'output' in result):
            if result.get('state') != 'APPLIED' or not isinstance(result.get('output'), str):
                raise bridge_error('PLAN_RESULT: node did not publish its output')
        outputs = {'report': result}
        if isinstance(result.get('output'), str):
            output = Path(result['output'])
            if not output.is_file() or not output.resolve().is_relative_to(self.root):
                raise bridge_error('PLAN_RESULT: missing or non-project output file')
            outputs['file'] = output
        return outputs
