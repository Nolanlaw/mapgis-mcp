"""FastMCP adapters for lazily bound tools with precompiled input schemas."""
from copy import deepcopy

from mcp.server.fastmcp.tools.base import Tool
from mcp.server.fastmcp.utilities.func_metadata import ArgModelBase, FuncMetadata
from mcp.types import ToolAnnotations
from pydantic import ConfigDict

from .schemas import tool_spec


class _ForwardedArguments(ArgModelBase):
    """Preserve every argument for the typed handler, including omitted defaults."""
    model_config = ConfigDict(extra='allow')

    def model_dump_one_level(self):
        return dict(self.model_extra or {})


def lazy_proxy(operations, name: str, description: str) -> Tool:
    spec = tool_spec(name)

    async def invoke(**arguments):
        # StructuredFastMCP validates the published schema. The handler still
        # runs its actual Pydantic model and operation-specific guards.
        return await operations.invoke(name, arguments)

    return Tool(name=name, fn=invoke, is_async=True, description=description,
                parameters=deepcopy(spec['parameters']), annotations=ToolAnnotations(**spec['annotations']),
                fn_metadata=FuncMetadata(arg_model=_ForwardedArguments))


def strip_schema_titles(schema: dict) -> None:
    """Walk schema locations only. Preserve field names and arbitrary default/example objects."""
    if not isinstance(schema, dict):
        return
    schema.pop('title', None)
    for keyword in ('properties', 'patternProperties', 'dependentSchemas', '$defs', 'definitions'):
        for child in schema.get(keyword, {}).values():
            strip_schema_titles(child)
    for keyword in ('items', 'additionalProperties', 'propertyNames', 'contains', 'not',
                    'if', 'then', 'else', 'unevaluatedItems', 'unevaluatedProperties'):
        if keyword in schema:
            strip_schema_titles(schema[keyword])
    for keyword in ('allOf', 'anyOf', 'oneOf', 'prefixItems'):
        for branch in schema.get(keyword, ()):
            strip_schema_titles(branch)
