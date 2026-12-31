"""Local binding and exact Host and Origin checks."""
from __future__ import annotations

from ipaddress import IPv6Address, ip_address
import re
from typing import Collection

_AUTHORITY = re.compile(r'(\[[0-9a-fA-F:.]+\]|[a-zA-Z0-9.-]+)(?::([0-9]{1,5}))?')
_HOST_LABEL = re.compile(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?')


def _host_name(value: str) -> str:
    try:
        return str(ip_address(value))
    except ValueError:
        name = value.lower()
        if len(name) <= 253 and all(_HOST_LABEL.fullmatch(label) for label in name.split('.')):
            return name
        raise ValueError('Invalid HTTP hostname') from None


def _loopback(host: str) -> bool:
    if host == 'localhost':
        return True
    try:
        return ip_address(host).is_loopback
    except ValueError:
        return False


def validate_streamable_http_config(host: str, allow_non_loopback: bool = False) -> str:
    """Normalize a bind address and require explicit opt-in outside loopback."""
    if '%' in host:
        raise ValueError('HTTP bind addresses must omit interface scope identifiers')
    if host.startswith('[') and host.endswith(']'):
        host = str(IPv6Address(host[1:-1]))
    host = _host_name(host)
    if not _loopback(host) and not allow_non_loopback:
        raise ValueError('Streamable HTTP requires a loopback host or --allow-non-loopback')
    return host


def _authority(value: str | None) -> tuple[str, int] | None:
    match = _AUTHORITY.fullmatch(value or '')
    if match is None:
        return None
    host, port = match.groups()
    try:
        name = str(IPv6Address(host[1:-1])) if host.startswith('[') else _host_name(host)
    except ValueError:
        return None
    port = int(port) if port is not None else 80
    return (name, port) if 0 < port <= 65535 else None


def validate_http_request_headers(host_header: str | None, origin_header: str | None,
                                  allowed_hosts: Collection[str]) -> bool:
    """Accept an exact HTTP authority and, when supplied, a same-origin browser request."""
    authority = _authority(host_header)
    if authority is None or authority not in {_authority(value) for value in allowed_hosts}:
        return False
    if origin_header is None:
        return True
    return origin_header.startswith('http://') and _authority(origin_header[7:]) == authority
