"""Native tool handlers."""
from __future__ import annotations

from typing import Literal


def register(runtime, tool):
    @tool
    def mapgis_native_workspace(action: str, workspace_id: str, parameters: dict,
                                expected_revision: int | None = None, request_id: str | None = None) -> dict:
        return runtime.workspaces.execute(action, workspace_id, parameters, expected_revision, request_id)

    @tool
    def mapgis_reconcile_native_request(request_id: str) -> dict:
        from ..native_backend import reconcile_native_request
        return reconcile_native_request(runtime.bridge, request_id)

    @tool
    def mapgis_native_file_info(file: str, expected_sha256: str) -> dict:
        from ..native_backend import native_file_info
        return native_file_info(runtime.root, file, expected_sha256)

    @tool
    def mapgis_prepare_native_operation(operation: str, file: str, expected_sha256: str, parameters: dict,
                                        request_id: str) -> dict:
        from ..native_backend import prepare_native_operation
        return prepare_native_operation(runtime.bridge, operation, file, expected_sha256, parameters, request_id)

    @tool
    def mapgis_private_control(action: Literal['policy', 'open', 'status', 'observe', 'act', 'close'],
                               module: str = '', session_id: str = '', parameters: dict | None = None,
                               request_id: str = '', token: str | None = None) -> dict:
        from ..private_control import private_control
        return private_control(runtime.bridge, action, module, session_id, parameters, request_id, token)

    @tool
    def mapgis_describe_sdk(library: str | None = None, class_name: str | None = None,
                            interface: str | None = None, member: str | None = None, offset: int = 0,
                            limit: int = 100) -> dict:
        from ..sdk_catalog import sdk_describe
        from ..sdk_flow import sdk_policy
        return sdk_describe(runtime.root, library, class_name, interface, member, offset, limit) | {'current_call_policy': sdk_policy()}

    @tool
    def mapgis_prepare_sdk_flow(parameters: dict, request_id: str) -> dict:
        from ..sdk_flow import prepare_sdk_flow
        return prepare_sdk_flow(runtime.bridge, parameters, request_id)
