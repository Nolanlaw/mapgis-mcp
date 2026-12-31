"""Interchange and provider routes."""
from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field


class InterchangeSource(BaseModel):
    model_config = ConfigDict(extra='forbid')
    file: str
    expected_sha256: Annotated[str, Field(pattern='^[a-f0-9]{64}$')]
    layer: str | None = None


def register(runtime, tool):
    root = runtime.root

    @tool
    def mapgis_interchange_export(
            sources: Annotated[list[InterchangeSource], Field(min_length=1, max_length=100)],
            target: Literal['arcgis_pro', 'surpac', 'coreldraw', 'qgis_gpkg', 'geosciml_lite'],
            output_dir: str, crs: str | dict | None = None, metadata: dict | None = None) -> dict:
        from ..interchange import export_interchange_package
        return export_interchange_package(root, [source.model_dump(exclude_none=True) for source in sources],
                                          target, output_dir, crs=crs, metadata=metadata)

    @tool
    def mapgis_interchange_verify(package_dir: str) -> dict:
        from ..interchange import verify_interchange_package
        return verify_interchange_package(root / package_dir)

    @tool
    def mapgis_provider_inspect(operation_id: str | None = None) -> dict:
        from ..providers import detect_providers
        return {'providers': detect_providers(root, operation_id=operation_id)}
