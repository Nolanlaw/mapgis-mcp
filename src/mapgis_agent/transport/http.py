"""Streamable HTTP endpoint."""
from __future__ import annotations

from typing import TYPE_CHECKING

from .http_policy import _loopback, validate_http_request_headers, validate_streamable_http_config

if TYPE_CHECKING:
    from mcp.server.fastmcp import FastMCP


def streamable_http_app(server: FastMCP, host: str, port: int, *, allow_non_loopback: bool = False):
    """Wrap the SDK's HTTP endpoint with exact authority and Origin checks."""
    from mcp.server.transport_security import TransportSecuritySettings
    from starlette.responses import PlainTextResponse

    host = validate_streamable_http_config(host, allow_non_loopback)
    if not 0 < port <= 65535:
        raise ValueError('HTTP port must be between 1 and 65535')
    names = {host}
    if _loopback(host) or host in {'0.0.0.0', '::'}:
        names.update({'localhost', '127.0.0.1', '::1'})
    authorities = (f'[{name}]' if ':' in name else name for name in names)
    allowed_hosts = {f'{authority}:{port}' for authority in authorities}
    server.settings.json_response = True
    # The outer ASGI guard also rejects duplicate headers and cross-alias Origins.
    # The SDK still validates Content-Type and enforces its request body limit.
    server.settings.transport_security = TransportSecuritySettings(enable_dns_rebinding_protection=False)
    app = server.streamable_http_app()

    async def guarded(scope, receive, send):
        if scope['type'] == 'http':
            hosts = [value.decode('latin-1') for key, value in scope['headers'] if key.lower() == b'host']
            origins = [value.decode('latin-1') for key, value in scope['headers'] if key.lower() == b'origin']
            if len(hosts) != 1 or not validate_http_request_headers(hosts[0], None, allowed_hosts):
                await PlainTextResponse('Invalid Host header', status_code=421)(scope, receive, send)
                return
            if origins and (len(origins) != 1 or not validate_http_request_headers(hosts[0], origins[0], allowed_hosts)):
                await PlainTextResponse('Invalid Origin header', status_code=403)(scope, receive, send)
                return
        await app(scope, receive, send)

    return guarded
