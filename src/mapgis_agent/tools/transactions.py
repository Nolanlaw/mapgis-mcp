"""Transactions tool handlers."""
from __future__ import annotations

from pydantic import StrictInt


def register(runtime, tool):
    @tool
    def mapgis_apply_patch(request_id: str, expected_epoch: StrictInt | None = None) -> dict:
        return runtime.bridge.apply(request_id, expected_epoch)

    @tool
    def mapgis_get_request(request_id: str) -> dict:
        return runtime.bridge.status(request_id)

    @tool
    def mapgis_compare_files(before: str, after: str, limit: int = 100) -> dict:
        from ..comparison import compare_native_files
        return compare_native_files(before, after, limit)

    @tool
    def mapgis_verify_request_output(request_id: str, file: str) -> dict:
        return runtime.bridge.verify_output(request_id, file)

    @tool
    def mapgis_cancel_request(request_id: str) -> dict:
        return runtime.bridge.cancel(request_id)

    @tool
    def mapgis_prepare_recovery(applied_request: str, later_file: str, expected_sha256: str,
                                request_id: str) -> dict:
        return runtime.bridge.recover(applied_request, later_file, expected_sha256, request_id)
