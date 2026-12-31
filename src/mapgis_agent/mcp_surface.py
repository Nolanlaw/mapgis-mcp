"""MCP presentation, protocol envelopes and modern tools."""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
from threading import Lock
from typing import TYPE_CHECKING, Annotated, Literal

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.server.fastmcp.tools.base import Tool
from mcp.types import CallToolResult, TextContent, ToolAnnotations
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt

from ._version import __version__
from .errors import classify_error
from .operations import find_operations
from .registry import SERVER_NAME, SURFACES
from .registry.lazy_tools import _Operations, _validate, _validators
from .registry.proxy import lazy_proxy, strip_schema_titles
from .response_codec import compact_json_bytes, maybe_spill, read_spilled_payload
from .transport.primitives import bridge_error, json_text, sha


if TYPE_CHECKING:
    from .jobs import JobContext


_DESCRIPTIONS = {
    'mapgis_discover': 'Rank operations or get a schema and example by operation_id.',
    'mapgis_environment': 'Check runtime, native routes and MCP surface.',
    'mapgis_inspect': 'Run a read-only op_id. Get arguments from discover.',
    'mapgis_execute': 'Run an operation or tool. Reuse request_id on retries. async_job persists.',
    'mapgis_sdk_flow': 'Describe SDK types or stage typed flows on owned copies. No raw addresses.',
    'mapgis_private_ui': 'Authorized private, exact-build non-server modules only. Observe first. No host input.',
    'mapgis_workspace': 'Edit isolated buffers with revision and request guards.',
    'mapgis_job_manage': 'Check, list or cancel jobs at safe checkpoints.',
    'mapgis_tx_commit': 'Publish a staged branch at expected_epoch. Reconcile interruptions.',
    'mapgis_tx_manage': 'Check or cancel requests. Read or advance publisher epoch.',
    'mapgis_tx_recovery': 'Reconcile, verify or stage recovery. Never replay blindly.',
    'mapgis_export_plot': 'Stage native EPS, MPJ, PDF/TIFF or series using native bounds.',
    'mapgis_audit_check': 'Audit topology, CRS, legend and changes. Options set labels and tolerances.',
    'mapgis_run_plan': 'Plan, resume, import MPJ or batch 1-32 steps. Batch supports compact and read_spill.',
    'mapgis_compare': 'Compare saved records, geometry, attributes, styles and CRS.',
    'mapgis_read_features': 'Page WT/WL/WP by hash and physical IDs. Preserve unknown CRS.',
    'mapgis_make_work_copy': 'Copy WT/WL/WP into project. Reuse request_id on retry.',
    'mapgis_prepare_patch': 'Stage attribute/style edits by physical IDs and hash on an owned copy.',
    'mapgis_prepare_file_operation': 'Stage a new WT/WL/WP from a saved file with explicit frame and hash.',
    'mapgis_prepare_native_project': 'Stage MPJ with copied layers, hashes and native frame. Requires runtime.',
    'mapgis_prepare_project_plot': 'Stage EPS and preview with MPJ hash, native bounds and paper size.',
}
_DIRECT_TOOLS = (
    'mapgis_read_features',
    'mapgis_make_work_copy',
    'mapgis_prepare_patch',
    'mapgis_prepare_file_operation',
    'mapgis_prepare_native_project',
    'mapgis_prepare_project_plot',
)


def select_surface(surface: str | None) -> str:
    selected = os.environ.get('MAPGIS_MCP_SURFACE', 'legacy') if surface is None else surface
    if selected not in SURFACES:
        raise ValueError('INVALID_SURFACE: choose legacy, compact or hybrid')
    return selected


def _annotations(*, read: bool = False, destructive: bool = False, idempotent: bool = True) -> ToolAnnotations:
    return ToolAnnotations(readOnlyHint=read, destructiveHint=destructive, idempotentHint=idempotent,
                           openWorldHint=False)


_READ = _annotations(read=True)
_PREPARE = _annotations()
_LIFECYCLE = _annotations(destructive=True, idempotent=False)
_CANCEL = _annotations(destructive=True)


class StructuredFastMCP(FastMCP):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._mcp_server.call_tool(validate_input=False)(self._call_tool_wire)

    async def run_stdio_async(self) -> None:
        # FastMCP.run() can also be called directly, outside the CLI guard.
        from .transport.bootstrap import protected_stdout
        from .transport.stdio import _run_guarded_stdio

        with protected_stdout() as protocol_output:
            await _run_guarded_stdio(self, protocol_output)

    async def _call_tool_wire(self, name: str, arguments: dict):
        result = await self.call_tool(name, arguments)
        if not isinstance(result, dict):
            return result
        content = []
        if os.environ.get('MAPGIS_MCP_WIRE_MODE') != 'structured_only':
            content.append(TextContent(type='text', text=compact_json_bytes(result).decode('utf-8')))
        return CallToolResult(content=content, structuredContent=result, isError=False)

    async def call_tool(self, name: str, arguments: dict):
        """Keep in-process dictionary results and sanitized structured errors."""
        try:
            tool = self._tool_manager.get_tool(name)
            if tool is None:
                raise bridge_error('UNKNOWN_TOOL')
            _validate(tool, arguments)
            return await tool.run(arguments, context=self.get_context())
        except Exception as exc:
            if isinstance(exc, ToolError) and exc.__cause__ is not None:
                exc = exc.__cause__
            error = classify_error(exc)
            return CallToolResult(content=[TextContent(type='text', text=compact_json_bytes(error).decode('utf-8'))],
                                  structuredContent=error, isError=True)


class _BatchStep(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    id: Annotated[str, Field(min_length=1)] | None = None
    op_id: Annotated[str, Field(min_length=1)]
    arguments: dict


class _Batch(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    steps: Annotated[list[_BatchStep], Field(min_length=1, max_length=32)]
    read_only: bool = True
    parallel: bool = True
    compact: bool = False
    spill_threshold_bytes: Annotated[int, Field(gt=0)] | None = None


def _batch_arguments(value, resolve):
    if isinstance(value, list):
        return [_batch_arguments(item, resolve) for item in value]
    if isinstance(value, dict):
        if value.keys() == {'$ref'}:
            ref = value['$ref']
            if not isinstance(ref, str) or not ref:
                raise bridge_error('INVALID_TOOL_ARGUMENTS: expected a batch reference')
            return resolve(ref)
        return {key: _batch_arguments(item, resolve) for key, item in value.items()}
    return value


def _run_batch(operations: _Operations, arguments: dict) -> dict:
    if 'read_spill' in arguments:
        page = arguments['read_spill']
        if (len(arguments) != 1 or not isinstance(page, dict) or 'sha256' not in page
                or page.keys() - {'sha256', 'offset', 'limit', 'key'}):
            raise bridge_error('INVALID_TOOL_ARGUMENTS: expected a payload digest and paging options')
        return read_spilled_payload(operations.root, page['sha256'], offset=page.get('offset', 0),
                                    limit=page.get('limit', 20), key=page.get('key'))

    batch = _Batch.model_validate(arguments)
    planned = {}
    needed = set()
    for number, step in enumerate(batch.steps, 1):
        identity = step.id or f'step_{number}'
        if identity in planned:
            raise bridge_error('INVALID_TOOL_ARGUMENTS: duplicate batch step ID')
        refs = []
        _batch_arguments(step.arguments, refs.append)
        references = {}
        for ref in refs:
            producer = max((key for key in planned if ref == key or ref.startswith(key + '.')),
                           key=len, default=None)
            if producer is None:
                raise bridge_error('INVALID_TOOL_ARGUMENTS: references require a preceding step')
            references[ref] = producer
            needed.add(producer)
        # Validate all independent calls before dispatch. Dependent calls must pass
        # the same binding and read-only checks once their arguments are concrete.
        call = None if refs else operations.plan(step.op_id, step.arguments, read_only=batch.read_only)
        planned[identity] = (step, call, references)

    results = {}

    def resolve(ref, producer):
        value = results[producer]
        if ref != producer:
            for field in ref[len(producer) + 1:].split('.'):
                if isinstance(value, dict) and field in value:
                    value = value[field]
                elif isinstance(value, (list, tuple)) and field.isdecimal() and int(field) < len(value):
                    value = value[int(field)]
                else:
                    raise bridge_error('INVALID_TOOL_ARGUMENTS: unknown batch result field')
        return value

    def execute(identity):
        step, call, references = planned[identity]
        if call is None:
            args = _batch_arguments(step.arguments, lambda ref: resolve(ref, references[ref]))
            call = operations.plan(step.op_id, args, read_only=batch.read_only)
        tool, bound = call
        if batch.compact and identity not in needed and 'compact' in tool.parameters.get('properties', {}):
            bound.setdefault('compact', True)
        result = operations.run(tool, bound)
        if identity in needed:
            results[identity] = result  # Keep references independent of response offloading.
        return {'id': identity, 'op_id': step.op_id,
                'result': maybe_spill(operations.root, result, threshold_bytes=batch.spill_threshold_bytes,
                                      kind=step.op_id)}

    parallel = batch.read_only and batch.parallel and not needed and len(planned) > 1
    if parallel:
        with ThreadPoolExecutor(max_workers=min(4, len(planned)), thread_name_prefix='mapgis-batch') as pool:
            steps = list(pool.map(execute, planned))
    else:
        steps = [execute(identity) for identity in planned]
    response = {'mode': 'batch', 'step_count': len(steps), 'succeeded': len(steps),
                'parallel': parallel, 'steps': steps}
    return maybe_spill(operations.root, response, threshold_bytes=batch.spill_threshold_bytes, kind='batch')


def create_modern_server(operations: _Operations, surface: str) -> StructuredFastMCP:
    """Register only public endpoints. Business handlers stay behind the router."""
    tools = []
    job_manager = None
    job_lock = Lock()

    def get_jobs():
        nonlocal job_manager
        with job_lock:
            if job_manager is None:
                from .jobs import JobManager
                jobs = JobManager(operations.root)
                jobs.reconcile_startup()
                job_manager = jobs
            return job_manager

    # Preserve startup recovery on existing projects, without creating a ledger
    # merely to serve discovery on a new project.
    if (operations.root / 'evidence' / 'jobs.sqlite3').is_file():
        get_jobs()

    def public(annotations):
        def register(fn):
            tool = Tool.from_function(fn, description=_DESCRIPTIONS[fn.__name__], annotations=annotations)
            strip_schema_titles(tool.parameters)
            tools.append(tool)
            return fn
        return register

    @public(_READ)
    async def mapgis_discover(query: str = '', module: str | None = None,
                              limit: Annotated[int, Field(ge=0)] = 20,
                              operation_id: str | None = None) -> dict:
        if operation_id is not None:
            return await asyncio.to_thread(operations.describe, operation_id, surface)
        return await asyncio.to_thread(find_operations, operations.root, query, module, limit)

    @public(_READ)
    async def mapgis_environment() -> dict:
        result = await operations.invoke('mapgis_get_capabilities', {})
        result['loaded_runtime'].update(surface=surface, tool_count=len(await server.list_tools()))
        return result

    @public(_READ)
    async def mapgis_inspect(op_id: str, arguments: dict) -> dict:
        def inspect():
            return operations.run(*operations.plan(op_id, arguments, read_only=True))
        return await asyncio.to_thread(inspect)

    @public(_LIFECYCLE)
    async def mapgis_execute(op_id: str, arguments: dict, async_job: StrictBool = False,
                             request_id: str | None = None) -> dict:
        tool, bound = await asyncio.to_thread(operations.plan, op_id, arguments, request_id)
        if not async_job:
            return await asyncio.to_thread(operations.run, tool, bound)

        def run(context: JobContext):
            context.update(10, 'validated')
            context.checkpoint()
            result = operations.run(tool, bound)
            context.update(95, 'recording_result')
            return result

        identity = request_id or bound.get('request_id') or None
        fingerprint = sha(json_text({'tool': tool.name, 'arguments': bound}).encode('utf-8'))
        jobs = await asyncio.to_thread(get_jobs)
        return await asyncio.to_thread(jobs.submit, op_id, run, request_id=identity, fingerprint=fingerprint)

    @public(_PREPARE)
    async def mapgis_sdk_flow(action: Literal['describe', 'prepare'], arguments: dict) -> dict:
        tool = 'mapgis_describe_sdk' if action == 'describe' else 'mapgis_prepare_sdk_flow'
        return await operations.invoke(tool, arguments)

    @public(_LIFECYCLE)
    async def mapgis_private_ui(action: Literal['policy', 'open', 'status', 'observe', 'act', 'close', 'macro'],
                                module: str = '', session_id: str = '', parameters: dict | None = None,
                                request_id: str = '', token: str | None = None) -> dict:
        if action == 'macro':
            return await operations.invoke('mapgis_run_ui_macro', {
                **(parameters or {}), 'session_id': session_id, 'request_id': request_id,
            })
        return await operations.invoke('mapgis_private_control', {
            'action': action, 'module': module, 'session_id': session_id, 'parameters': parameters,
            'request_id': request_id, 'token': token,
        })

    @public(_LIFECYCLE)
    async def mapgis_workspace(kind: Literal['native', 'project'], action: str, workspace_id: str,
                               parameters: dict, expected_revision: StrictInt | None = None,
                               request_id: str | None = None) -> dict:
        tool = 'mapgis_native_workspace' if kind == 'native' else 'mapgis_project_workspace'
        return await operations.invoke(tool, {'action': action, 'workspace_id': workspace_id, 'parameters': parameters,
                                              'expected_revision': expected_revision, 'request_id': request_id})

    @public(_CANCEL)
    async def mapgis_job_manage(action: Literal['status', 'list', 'cancel'], job_id: str | None = None,
                                limit: Annotated[int, Field(ge=0, le=100)] = 20,
                                include_result: StrictBool = True) -> dict:
        jobs = await asyncio.to_thread(get_jobs)
        if action == 'list':
            return {'jobs': await asyncio.to_thread(jobs.list_jobs, limit, include_result=include_result)}
        if job_id is None:
            raise bridge_error('INVALID_TOOL_ARGUMENTS: job_id is required')
        method = jobs.status if action == 'status' else jobs.cancel
        return await asyncio.to_thread(method, job_id)

    @public(_PREPARE)
    async def mapgis_tx_commit(request_id: str, expected_epoch: Annotated[StrictInt, Field(ge=0)]) -> dict:
        return await asyncio.to_thread(lambda: operations.bridge.apply(request_id, expected_epoch))

    @public(_LIFECYCLE)
    async def mapgis_tx_manage(action: Literal['status', 'cancel', 'current_epoch', 'advance_epoch'],
                               request_id: str | None = None) -> dict:
        bridge = await asyncio.to_thread(lambda: operations.bridge)
        if action in {'current_epoch', 'advance_epoch'}:
            method = bridge.current_epoch if action == 'current_epoch' else bridge.advance_epoch
            return {'epoch': await asyncio.to_thread(method)}
        if request_id is None:
            raise bridge_error('INVALID_TOOL_ARGUMENTS: request_id is required')
        return await asyncio.to_thread(bridge.status if action == 'status' else bridge.cancel, request_id)

    @public(_PREPARE)
    async def mapgis_tx_recovery(action: Literal['artifact', 'native', 'prepare', 'verify'], arguments: dict) -> dict:
        tool = {'artifact': 'mapgis_reconcile_artifact', 'native': 'mapgis_reconcile_native_request',
                'prepare': 'mapgis_prepare_recovery', 'verify': 'mapgis_verify_request_output'}[action]
        return await operations.invoke(tool, arguments)

    @public(_PREPARE)
    async def mapgis_export_plot(action: Literal['native', 'project', 'convert', 'series'], arguments: dict) -> dict:
        tool = {'native': 'mapgis_prepare_native_plot', 'project': 'mapgis_prepare_project_plot',
                'convert': 'mapgis_prepare_plot_export', 'series': 'mapgis_prepare_map_series'}[action]
        return await operations.invoke(tool, arguments)

    audit = lazy_proxy(operations, 'mapgis_audit_check', _DESCRIPTIONS['mapgis_audit_check'])
    strip_schema_titles(audit.parameters)
    tools.append(audit)

    @public(_LIFECYCLE)
    async def mapgis_run_plan(action: Literal['plan', 'diff', 'apply', 'resume', 'import_mpj', 'batch'],
                              arguments: dict) -> dict:
        if action == 'batch':
            return await asyncio.to_thread(_run_batch, operations, arguments)
        from .map_plan import MapPlanEngine
        engine = MapPlanEngine(operations.root, operation_runner=operations)
        if 'executor' in arguments:
            raise bridge_error('INVALID_TOOL_ARGUMENTS: executor is local-only')
        return await asyncio.to_thread(getattr(engine, action), **arguments)

    @public(_READ)
    async def mapgis_compare(before: str, after: str, limit: Annotated[int, Field(ge=0, le=1000)] = 100) -> dict:
        return await operations.invoke('mapgis_compare_files', {'before': before, 'after': after, 'limit': limit})

    if surface == 'hybrid':
        tools.extend(lazy_proxy(operations, name, _DESCRIPTIONS[name]) for name in _DIRECT_TOOLS)
    server = StructuredFastMCP(SERVER_NAME, tools=tools)
    server._mcp_server.version = __version__
    return server


_CARTOGRAPHY = """# 地质制图参考

- GB/T 958-2015《区域地质图图例》现行，2025-11-03 复审结论为继续有效。[国家标准信息公共服务平台](https://std.samr.gov.cn/gb/search/gbDetailed?id=71F772D80B51D3A7E05397BE0A0AB82A)
- DZ/T 0179-2025《地质图用色标准及用色原则（1∶50 000～1∶250 000）》现行，自 2025-12-31 实施。[国家数字标准馆](https://www.ndls.org.cn/standard/detail/5f981a8c4c23427569015cfc43372e7a)
- CGCS2000 三度带中央经线 120°E。EPSG:4528 带号 40 的假东距为 40,500,000 m，EPSG:4549 假东距为 500,000 m，差值为 40,000,000 m。[EPSG:4528](https://epsg.org/crs_4528/CGCS2000-3-degree-Gauss-Kruger-zone-40.html) [EPSG:4549](https://epsg.org/crs_4549/CGCS2000-3-degree-Gauss-Kruger-CM-120E.html)

出图前核对坐标轴顺序、长度单位、带号和范围。对投影信息缺失的图层，先查证来源并核验独立控制点。
成果验收包括图例与用色、原生文件读回和 PDF/TIFF 输出检查。
"""

_PROMPTS = {
    'geological-map-production': ('Produce an editable geological map',
        'Confirm map extent, the declared CRS and scale, layer order, symbol library and geological classifications. '
        'Read mapgis://standards/cartography. Inspect source fingerprints and build a portable MPJ with copied '
        'dependencies. Use native bounds for plotting and check saved EPS and PDF/TIFF against the scale and legend.'),
    'topology-clean-polygonize': ('Build topologically consistent geological areas',
        'Identify boundary lines by physical ID. Preserve faults and contours as separate roles. Confirm the '
        'coordinate unit and tolerance, node real intersections, inspect dangles and cuts, and verify holes and shared '
        'arcs in the new WP. Compare the result against the original interpretation before publication.'),
    'geochemistry-anomaly-workflow': ('Map geochemical anomalies with traceable thresholds',
        'Bind the assay table and sample coordinates. Audit units, detection limits and invalid samples. Choose a '
        'geological or sampling domain, record the estimator and test threshold sensitivity. Preserve separate '
        'background, anomaly and eligibility fields and verify the mapped attributes against the table.'),
    'drillhole-section-column': ('Prepare editable drillhole sections and columns',
        'Verify collar, survey and interval keys, depths, azimuth and dip conventions. Confirm the CRS, section '
        'direction, offset and scale. Preserve measured depths and distinguish trajectory interpolation from observations. '
        'Check interval alignment and verify the editable map artifacts.'),
    'scan-to-vector-geology': ('Trace and review geology from a georeferenced scan',
        'Register scan bytes and verify georeferencing against independent control points. Use bounded windows for '
        'candidate extraction, classify boundaries and fault or contour traces with source review, and reconcile '
        'tile boundaries. Publish only reviewed vector branches with uncertainty and input fingerprints recorded.'),
}


def register_resources_and_prompts(server: FastMCP, legacy: FastMCP, root: Path, surface: str,
                                   operations: _Operations | None = None) -> None:
    if operations is None:
        operations = _Operations(legacy, root)

    @server.resource('mapgis://operations/catalog', mime_type='application/json')
    async def operations_catalog() -> str:
        return json_text(await asyncio.to_thread(find_operations, root))

    @server.resource('mapgis://operations/{operation_id}', mime_type='application/json')
    async def operation_details(operation_id: str) -> str:
        return json_text(await asyncio.to_thread(operations.describe, operation_id, surface))

    @server.resource('mapgis://help/{module}/{topic_id}', mime_type='application/json')
    async def help_topic(module: str, topic_id: str) -> str:
        from .native_help import search_native_help
        return json_text(await asyncio.to_thread(search_native_help, root, module, topic_id=topic_id))

    @server.resource('mapgis://standards/cartography', mime_type='text/markdown')
    def cartography_standards() -> str:
        return _CARTOGRAPHY

    def prompt_for(steps: str):
        def render(task: str = '') -> str:
            return steps + (f'\n\nTask context\n{task}' if task else '')
        return render

    for name, (title, steps) in _PROMPTS.items():
        server.prompt(name=name, description=title)(prompt_for(steps))
