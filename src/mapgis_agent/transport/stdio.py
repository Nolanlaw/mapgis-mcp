"""Serve MCP over a protected output descriptor."""
from contextlib import contextmanager
import os
import sys


@contextmanager
def _protocol_input():
    # On Windows a blocking pipe read on fd 0 can stall extension DLL
    # initialization (notably NumPy) until the client sends another request.
    # Keep the pipe exclusively on the duplicated descriptor during service.
    if os.name != 'nt' or sys.stdin.fileno() != 0 or sys.stdin.isatty():
        yield None
        return
    with os.fdopen(os.dup(0), 'r', encoding='utf-8', errors='replace') as protocol:
        with open(os.devnull, 'rb') as idle:
            os.dup2(idle.fileno(), 0)
            try:
                yield protocol
            finally:
                os.dup2(protocol.fileno(), 0)


async def _run_guarded_stdio(server, protocol_output):
    import anyio
    from mcp.server.stdio import stdio_server

    protocol = server._mcp_server
    with _protocol_input() as source:
        stdin = anyio.wrap_file(source) if source is not None else None
        async with stdio_server(stdin=stdin, stdout=anyio.wrap_file(protocol_output)) as (read, write):
            await protocol.run(read, write, protocol.create_initialization_options())
