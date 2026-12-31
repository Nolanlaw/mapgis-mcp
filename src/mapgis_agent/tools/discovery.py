"""Legacy discovery reflects the tools registered in this process."""
from copy import deepcopy

from ..operations import add_operation_schema, find_operations
from ..registry.schemas import registered_input_schemas


def register(runtime, tool):
    @tool
    def mapgis_search_native_help(module: str, query: str = '', topic_id: str | None = None, limit: int = 10) -> dict:
        from ..native_help import search_native_help
        return search_native_help(runtime.root, module, query, topic_id, limit)

    @tool
    def mapgis_find_operations(query: str = '', module: str | None = None) -> dict:
        return find_operations(runtime.root, query, module)

    @tool
    async def mapgis_describe_operation(operation_id: str) -> dict:
        # The host may replace this public binding after server construction.
        from .. import server
        result = server.describe_operation(runtime.root, operation_id)
        if not result['executable_by_mcp']:
            return result | {'execution_status': 'HOST_OBSERVATION_REQUIRED'}
        name = result['execution']['tool']
        if runtime.legacy is not None:
            bound = runtime.legacy._tool_manager.get_tool(name)
            schema = bound.parameters if bound else None
        else:
            schema = registered_input_schemas().get(name)
        if schema is None:
            return result | {
                'executable_by_mcp': False, 'execution_status': 'MCP_TOOL_NOT_LOADED',
                'availability': 'RUNTIME_RELOAD_REQUIRED',
                'resolution': 'Use a fresh existing stdio/CLI entry for this source revision; '
                              'the described tool is not registered in this process.',
            }
        return add_operation_schema(result, deepcopy(schema)) | {'execution_status': 'MCP_TOOL_AVAILABLE'}
