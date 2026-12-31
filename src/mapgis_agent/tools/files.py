"""Files tool handlers."""
from __future__ import annotations

from pydantic import StrictBool
from typing import Literal


def register(runtime, tool):
    @tool
    def mapgis_inspect_file(file: str, offset: int = 0, limit: int = 10, fields: list[str] | None = None,
                            include_style: StrictBool = True, summary_only: StrictBool = False,
                            compact: StrictBool = False) -> dict:
        if fields is None and include_style and (not summary_only) and (not compact):
            return runtime.bridge.inspect(file, offset, limit)
        return runtime.bridge.inspect(file, offset, limit, fields=fields, include_style=include_style,
                                      summary_only=summary_only, compact=compact)

    @tool
    def mapgis_read_features(file: str, expected_sha256: str, record_ids: list[int] | None = None,
                             offset: int = 0, limit: int = 100, fields: list[str] | None = None,
                             geometry_mode: Literal['full', 'bbox', 'centroid', 'none'] = 'full',
                             include_style: StrictBool = True, compact: StrictBool = False,
                             summary_only: StrictBool = False) -> dict:
        from ..features import read_features
        return read_features(file, expected_sha256, record_ids, offset, limit, fields=fields,
                             geometry_mode=geometry_mode, include_style=include_style, compact=compact,
                             summary_only=summary_only)

    @tool
    def mapgis_prepare_file_operation(operation_id: str, file: str, expected_sha256: str, template: dict,
                                      parameters: dict, request_id: str,
                                      record_ids: list[int] | None = None) -> dict:
        from ..features import prepare_file_operation
        return prepare_file_operation(runtime.bridge, operation_id, file, expected_sha256, template, parameters,
                                      request_id, record_ids)

    @tool
    def mapgis_make_work_copy(source: str, request_id: str) -> dict:
        return runtime.bridge.copy(source, request_id)

    @tool
    def mapgis_prepare_patch(file: str, expected_sha256: str, record_ids: list[int], request_id: str,
                             attributes: dict | None = None, style: dict | None = None,
                             attribute_updates: dict | None = None, style_updates: dict | None = None) -> dict:
        return runtime.bridge.prepare(file, expected_sha256, record_ids, request_id, attributes, style,
                                      attribute_updates, style_updates)
