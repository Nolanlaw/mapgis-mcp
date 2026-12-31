"""Native edit tool handlers."""
from __future__ import annotations

from pydantic import StrictInt


def register(runtime, tool):
    @tool
    def mapgis_native_legend_info(file: str, expected_sha256: str) -> dict:
        from ..native_legend import native_legend_info
        return native_legend_info(runtime.root, file, expected_sha256)

    @tool
    def mapgis_prepare_native_legend(items: list[dict], parameters: dict, request_id: str) -> dict:
        from ..native_legend import prepare_native_legend
        return prepare_native_legend(runtime.bridge, items, parameters, request_id)

    @tool
    def mapgis_native_project_parameters_info(file: str, expected_sha256: str) -> dict:
        from ..native_project_parameters import native_project_parameters_info
        return native_project_parameters_info(runtime.root, file, expected_sha256)

    @tool
    def mapgis_prepare_project_parameters(file: str, expected_sha256: str, changes: dict, template: dict,
                                          request_id: str) -> dict:
        from ..native_project_parameters import prepare_project_parameters
        return prepare_project_parameters(runtime.bridge, file, expected_sha256, changes, template, request_id)

    @tool
    def mapgis_prepare_native_subset(file: str, expected_sha256: str, record_ids: list[StrictInt],
                                     template: dict, request_id: str, transform: dict | None = None,
                                     target: dict | None = None) -> dict:
        from ..native_com import prepare_native_subset
        return prepare_native_subset(runtime.bridge, file, expected_sha256, record_ids, template, request_id,
                                     transform, target)
