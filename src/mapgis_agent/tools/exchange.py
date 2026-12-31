"""Exchange tool handlers."""
from __future__ import annotations


def register(runtime, tool):
    @tool
    def mapgis_query_attributes(file: str, expected_sha256: str, sql: str, limit: int = 1000) -> dict:
        from ..exchange import query_attributes
        return query_attributes(file, expected_sha256, sql, limit)

    @tool
    def mapgis_prepare_export(file: str, expected_sha256: str, driver: str, request_id: str) -> dict:
        from ..exchange import prepare_export
        return prepare_export(runtime.bridge, file, expected_sha256, driver, request_id)

    @tool
    def mapgis_prepare_import(file: str, expected_sha256: str, template: dict, request_id: str,
                              layer: str | None = None, expected_members: dict[str, str] | None = None,
                              multipart: str = 'reject', reproject: bool = False) -> dict:
        from ..exchange import prepare_import
        return prepare_import(runtime.bridge, file, expected_sha256, template, request_id, layer, expected_members,
                              multipart, reproject)

    @tool
    def mapgis_vector_source_info(file: str, layer: str | None = None) -> dict:
        from ..exchange import vector_source_info
        return vector_source_info(file, layer)
