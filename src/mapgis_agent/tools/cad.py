"""Cad tool handlers."""
from __future__ import annotations

from ..cad_exchange import DxfExportParameters, DxfImportParameters, DxfSource


def register(runtime, tool):
    @tool
    def mapgis_dxf_source_info(file: str, expected_sha256: str | None = None, layout: str = 'Model') -> dict:
        from ..cad_exchange import dxf_source_info
        return dxf_source_info(file, expected_sha256, layout)

    @tool
    def mapgis_prepare_dxf_export(files: list[DxfSource], parameters: DxfExportParameters,
                                  request_id: str) -> dict:
        from ..cad_exchange import prepare_dxf_export
        return prepare_dxf_export(runtime.bridge, [v.model_dump() for v in files], parameters, request_id)

    @tool
    def mapgis_prepare_dxf_import(file: str, expected_sha256: str, expected_members: dict[str, str],
                                  parameters: DxfImportParameters, template: dict, request_id: str) -> dict:
        from ..cad_exchange import prepare_dxf_import
        return prepare_dxf_import(runtime.bridge, file, expected_sha256, expected_members, parameters, template,
                                  request_id)
