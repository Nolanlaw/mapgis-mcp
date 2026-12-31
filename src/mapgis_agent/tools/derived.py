"""Derived tool handlers."""
from __future__ import annotations


def register(runtime, tool):
    @tool
    def mapgis_prepare_annotations(file: str, expected_sha256: str, field: str, template: dict,
                                   request_id: str) -> dict:
        from ..derived import prepare_annotations
        return prepare_annotations(runtime.bridge, file, expected_sha256, field, template, request_id)

    @tool
    def mapgis_prepare_seams(files: list[dict], parameters: dict, template: dict, request_id: str) -> dict:
        from ..derived import prepare_seams
        return prepare_seams(runtime.bridge, files, parameters, template, request_id)

    @tool
    def mapgis_prepare_attribute_report(file: str, expected_sha256: str, sql: str, request_id: str,
                                        limit: int = 100000) -> dict:
        from ..derived import prepare_attribute_report
        return prepare_attribute_report(runtime.bridge, file, expected_sha256, sql, request_id, limit)
