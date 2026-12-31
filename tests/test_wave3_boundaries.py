"""Integration checks for the module launcher and public error boundary."""
import asyncio
import json
from pathlib import Path
import subprocess
import sys

import pytest

from mapgis_agent import core, foundation
from mapgis_agent.server import build_server


def test_module_stdio_guard_precedes_discovery_import(tmp_path):
    # A module launched with -m runs as __main__, bypassing the package script.
    script = r"""
import os, runpy, sys
sys.path.insert(0, sys.argv.pop(1))
class DiagnosticImport:
    def find_spec(self, fullname, path=None, target=None):
        if fullname == 'mapgis_agent.operations':
            print('discovery-print', flush=True)
            os.write(1, b'discovery-fd1\n')
sys.meta_path.insert(0, DiagnosticImport())
runpy.run_module('mapgis_agent.server', run_name='__main__', alter_sys=True)
"""
    source = Path(__file__).resolve().parents[1] / 'src'
    result = subprocess.run(
        [sys.executable, '-s', '-B', '-X', 'utf8', '-c', script, str(source),
         '--root', str(tmp_path), '--surface', 'hybrid'],
        input='', capture_output=True, encoding='utf-8', timeout=20, check=True,
    )
    assert result.stdout == ''
    assert 'discovery-print' in result.stderr and 'discovery-fd1' in result.stderr


def test_request_serialization_keeps_legacy_contract():
    assert core.BridgeError is foundation.BridgeError
    assert core.json_text(obj={'z': 1, 'a': '地层'}) == '{"a": "地层", "z": 1}'
    for value in (float('nan'), float('inf'), float('-inf')):
        with pytest.raises(ValueError):
            core.json_text({'value': value})


def test_phase4_codes_survive_the_mcp_envelope(tmp_path):
    families = {
        'DOMAIN_PRECONDITION': ('PLAN_AUDIT_FAILED', 'CONTROL_ILL_CONDITIONED', 'PAGE_ELEMENT_OUT_OF_BOUNDS'),
        'GEODETIC_CONTRACT': ('CRS_MISMATCH',),
        'VALIDATION_ERROR': ('ATTRIBUTE_ENCODING_ERROR', 'NATIVE_NODE_LIMIT_EXCEEDED'),
        'NATIVE_RUNTIME': ('LICENSE_SERVER_UNAVAILABLE', 'NATIVE_DLL_INIT_FAILED', 'PRIVATE_DESKTOP_FAILED'),
    }
    server = build_server(tmp_path, 'hybrid')

    @server.tool()
    def error_probe(code: str) -> dict:
        raise foundation.BridgeError(code + ': what-is-wrong with D:/private/map.wp')

    async def check():
        for category, codes in families.items():
            for code in codes:
                response = await server.call_tool('error_probe', {'code': code})
                assert response.isError and response.structuredContent['error_code'] == code
                assert response.structuredContent['category'] == category
                assert json.loads(response.content[0].text) == response.structuredContent
                # Problems that the caller can correct are explained. Paths never are.
                assert ('what-is-wrong' in response.content[0].text) == (category != 'NATIVE_RUNTIME')
                assert 'private' not in response.content[0].text

    asyncio.run(check())
