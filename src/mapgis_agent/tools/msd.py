"""Msd tool handlers."""
from __future__ import annotations

from pydantic import StrictInt

from ..native_msd import MsdParameters, MsiSource


def register(runtime, tool):
    @tool
    def mapgis_msd_source_info(file: str, expected_sha256: str | None = None) -> dict:
        from ..native_msd import msd_source_info
        return msd_source_info(file, expected_sha256)

    @tool
    def mapgis_native_msd_info(file: str, expected_sha256: str, expected_members: dict[str, str],
                               query_bounds: list[float] | None = None) -> dict:
        from ..native_msd import native_msd_info
        return native_msd_info(runtime.root, file, expected_sha256, expected_members, query_bounds)

    @tool
    def mapgis_prepare_native_msd(images: list[MsiSource], parameters: MsdParameters, request_id: str) -> dict:
        from ..native_msd import prepare_native_msd
        return prepare_native_msd(runtime.bridge, [v.model_dump() for v in images], parameters, request_id)

    @tool
    def mapgis_prepare_msd_edit(file: str, expected_sha256: str, expected_members: dict[str, str],
                                remove_indexes: list[StrictInt], add_images: list[MsiSource],
                                parameters: MsdParameters, request_id: str) -> dict:
        from ..native_msd import prepare_msd_edit
        return prepare_msd_edit(runtime.bridge, file, expected_sha256, expected_members, remove_indexes,
                                [v.model_dump() for v in add_images], parameters, request_id)
