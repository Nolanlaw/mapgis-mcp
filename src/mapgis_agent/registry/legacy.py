"""Full legacy registry, constructed only on explicit request."""
from mcp.server.fastmcp import FastMCP

from .._version import __version__
from . import SERVER_NAME
from .bindings import ToolContext, bind_family
from .schemas import legacy_manifest


def _legacy_registry(bridge, workspaces):
    runtime = ToolContext(bridge.root, bridge, workspaces)
    manifest = legacy_manifest()
    tools = {}
    for family in dict.fromkeys(row['family'] for row in manifest.values()):
        tools.update(bind_family(family, runtime))
    # Preserve the exact original listing order across noncontiguous families.
    runtime.legacy = FastMCP(SERVER_NAME, tools=[tools[name] for name in manifest])
    runtime.legacy._mcp_server.version = __version__
    return runtime.legacy
