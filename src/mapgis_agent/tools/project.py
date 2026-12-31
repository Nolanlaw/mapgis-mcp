"""Project tool handlers."""
from __future__ import annotations


def register(runtime, tool):
    @tool
    def mapgis_project_workspace(action: str, workspace_id: str, parameters: dict,
                                 expected_revision: int | None = None, request_id: str | None = None) -> dict:
        return runtime.projects.execute(action, workspace_id, parameters, expected_revision, request_id)

    @tool
    def mapgis_native_project_info(file: str, expected_sha256: str) -> dict:
        from ..native_project import native_project_info
        return native_project_info(runtime.root, file, expected_sha256)

    @tool
    def mapgis_prepare_native_project(layers: list[dict], parameters: dict, request_id: str) -> dict:
        from ..native_project import prepare_native_project
        return prepare_native_project(runtime.bridge, layers, parameters, request_id)

    @tool
    def mapgis_prepare_project_edit(file: str, expected_sha256: str, layers: list[dict], request_id: str,
                                    environment: dict | None = None) -> dict:
        from ..native_project import prepare_project_edit
        return prepare_project_edit(runtime.bridge, file, expected_sha256, layers, request_id, environment)
