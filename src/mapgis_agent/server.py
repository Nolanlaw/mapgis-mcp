"""Entry points for MapGIS MCP over protected stdio and Streamable HTTP."""
from __future__ import annotations

import argparse
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from .transport.bootstrap import run_with_stdio_guard

if TYPE_CHECKING:
    from mcp.server.fastmcp import FastMCP


def _legacy_registry(bridge, workspaces) -> FastMCP:
    from .registry.legacy import _legacy_registry as build_legacy
    return build_legacy(bridge, workspaces)


def build_server(root: str | Path, surface: Literal['legacy', 'compact', 'hybrid'] | None = None) -> FastMCP:
    from .mcp_surface import create_modern_server, register_resources_and_prompts, select_surface
    from .registry.lazy_tools import _Operations

    surface = select_surface(surface)
    legacy = None
    if surface == 'legacy':
        from .core import Bridge
        from .workspace import NativeWorkspaces
        bridge = Bridge(root)
        server = legacy = _legacy_registry(bridge, NativeWorkspaces(bridge))
        operations = _Operations(legacy, bridge.root, bridge)
    else:
        operations = _Operations(None, Path(root))
        server = create_modern_server(operations, surface)
    register_resources_and_prompts(server, legacy, operations.root, surface, operations)
    return server


def main(*, default_root: Path | None = None, protocol_output=None):
    from .registry import SURFACES

    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, required=default_root is None, default=default_root)
    parser.add_argument("--surface", choices=SURFACES)
    parser.add_argument("--transport", choices=("stdio", "streamable-http"), default="stdio")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--allow-non-loopback", action="store_true")
    args = parser.parse_args()
    if args.transport == 'streamable-http':
        import uvicorn
        from .transport.http import streamable_http_app
        from .transport.http_policy import validate_streamable_http_config

        try:
            host = validate_streamable_http_config(args.host, args.allow_non_loopback)
        except ValueError as exc:
            parser.error(str(exc))
        if not 0 < args.port <= 65535:
            parser.error('--port must be between 1 and 65535')
        server = build_server(args.root, surface=args.surface)
        app = streamable_http_app(server, host, args.port, allow_non_loopback=args.allow_non_loopback)
        uvicorn.run(app, host=host, port=args.port, proxy_headers=False)
    else:
        server = build_server(args.root, surface=args.surface)
        if protocol_output is None:
            server.run(transport='stdio')
        else:
            import anyio
            from .transport.stdio import _run_guarded_stdio

            anyio.run(_run_guarded_stdio, server, protocol_output)


if __name__ == '__main__':
    run_with_stdio_guard(main)
else:
    # Public compatibility bindings. The -m entry must reserve fd 1 before
    # importing discovery, schemas or transport implementations.
    from .operations import describe_operation, find_operations
    from .registry import SURFACES
    from .registry.schemas import registered_input_schemas
    from .transport.http import streamable_http_app
    from .transport.http_policy import validate_http_request_headers, validate_streamable_http_config
    from .transport.stdio import _run_guarded_stdio
