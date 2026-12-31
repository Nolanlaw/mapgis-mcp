"""Vector tool handlers."""
from __future__ import annotations

from typing import Literal

from ..multimedia import MultimediaParameters


def register(runtime, tool):
    @tool
    def mapgis_prepare_creation(features: dict, template: dict, request_id: str) -> dict:
        from ..creation import prepare_creation
        return prepare_creation(runtime.bridge, features, template, request_id)

    @tool
    def mapgis_prepare_vector_operation(operation_id: str, features: dict, template: dict,
                                        parameters: dict, request_id: str) -> dict:
        from ..vector import prepare_vector_operation
        return prepare_vector_operation(runtime.bridge, operation_id, features, template, parameters, request_id)

    @tool
    def mapgis_prepare_multimedia(file: str, expected_sha256: str, parameters: MultimediaParameters,
                                  request_id: str) -> dict:
        from ..multimedia import prepare_multimedia
        return prepare_multimedia(runtime.bridge, file, expected_sha256, parameters.model_dump(), request_id)

    @tool
    def mapgis_prepare_attribute_schema(file: str, expected_sha256: str, fields: list[dict],
                                        request_id: str,
                                        table: Literal['primary', 'arc', 'node'] = 'primary',
                                        attribute_updates: dict | None = None) -> dict:
        from ..attributes import prepare_attribute_schema
        return prepare_attribute_schema(runtime.bridge, file, expected_sha256, fields, request_id, table,
                                        attribute_updates)

    @tool
    def mapgis_read_wp_arcs(file: str, expected_sha256: str, offset: int = 0, limit: int = 20,
                            arc_ids: list[int] | None = None) -> dict:
        from ..topology import read_wp_arcs
        return read_wp_arcs(file, expected_sha256, offset, limit, arc_ids)

    @tool
    def mapgis_prepare_delete(file: str, expected_sha256: str, record_ids: list[int], request_id: str) -> dict:
        from ..deletion import prepare_deletion
        return prepare_deletion(runtime.bridge, file, expected_sha256, record_ids, request_id)
