"""Network tool handlers."""
from __future__ import annotations


def register(runtime, tool):
    @tool
    def mapgis_analyze_network(file: str, expected_sha256: str, parameters: dict) -> dict:
        from ..network import analyze_network
        return analyze_network(file, expected_sha256, parameters)

    @tool
    def mapgis_prepare_network(file: str, expected_sha256: str, parameters: dict, template: dict,
                               request_id: str) -> dict:
        from ..network import prepare_network
        return prepare_network(runtime.bridge, file, expected_sha256, parameters, template, request_id)
