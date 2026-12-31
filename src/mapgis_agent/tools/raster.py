"""Raster tool handlers."""
from __future__ import annotations

from pydantic import Field, StrictInt
from typing import Annotated

from ..raster_classification import ClassificationParameters
from ..raster_fusion import FusionParameters
from ..raster_processing import ImageParameters, RasterReference
from ..raster_vectorization import RasterVectorParameters


def register(runtime, tool):
    @tool
    def mapgis_prepare_raster_processing(file: str, expected_sha256: str, parameters: ImageParameters,
                                         template: dict, request_id: str,
                                         expected_members: dict | None = None) -> dict:
        from ..raster_processing import prepare_raster_processing
        return prepare_raster_processing(runtime.bridge, file, expected_sha256, parameters, template, request_id,
                                         expected_members)

    @tool
    def mapgis_prepare_raster_classification(file: str, expected_sha256: str,
                                             parameters: ClassificationParameters, template: dict,
                                             request_id: str, expected_members: dict | None = None) -> dict:
        from ..raster_classification import prepare_raster_classification
        return prepare_raster_classification(runtime.bridge, file, expected_sha256, parameters, template,
                                             request_id, expected_members)

    @tool
    def mapgis_prepare_raster_crop(file: str, expected_sha256: str,
                                   window: Annotated[list[StrictInt], Field(min_length=4, max_length=4)],
                                   template: dict, request_id: str, expected_members: dict | None = None) -> dict:
        from ..raster_crop import prepare_raster_crop
        return prepare_raster_crop(runtime.bridge, file, expected_sha256, window, template, request_id,
                                   expected_members)

    @tool
    def mapgis_prepare_raster_mosaic(sources: Annotated[list[dict], Field(min_length=1, max_length=1000)],
                                     parameters: dict, template: dict, request_id: str) -> dict:
        from ..raster_composite import prepare_raster_mosaic
        return prepare_raster_mosaic(runtime.bridge, sources, parameters, template, request_id)

    @tool
    def mapgis_prepare_raster_mask(file: str, expected_sha256: str, parameters: dict, template: dict,
                                   request_id: str, expected_members: dict | None = None) -> dict:
        from ..raster_composite import prepare_raster_mask
        return prepare_raster_mask(runtime.bridge, file, expected_sha256, parameters, template, request_id,
                                   expected_members)

    @tool
    def mapgis_raster_source_info(file: str, expected_sha256: str | None = None) -> dict:
        from ..native_raster import raster_source_info
        return raster_source_info(file, expected_sha256)

    @tool
    def mapgis_prepare_native_raster(operation: str, file: str, expected_sha256: str, parameters: dict,
                                     request_id: str, expected_members: dict | None = None) -> dict:
        from ..native_raster import prepare_native_raster
        return prepare_native_raster(runtime.bridge, operation, file, expected_sha256, parameters, request_id,
                                     expected_members)

    @tool
    def mapgis_prepare_raster_warp(file: str, expected_sha256: str, parameters: dict, request_id: str,
                                   expected_members: dict | None = None) -> dict:
        from ..native_raster import prepare_raster_warp
        return prepare_raster_warp(runtime.bridge, file, expected_sha256, parameters, request_id, expected_members)

    @tool
    def mapgis_prepare_raster_vectorization(file: str, expected_sha256: str,
                                            parameters: RasterVectorParameters, template: dict,
                                            request_id: str,
                                            expected_members: dict[str, str] | None = None) -> dict:
        from ..raster_vectorization import prepare_raster_vectorization
        return prepare_raster_vectorization(runtime.bridge, file, expected_sha256, parameters, template,
                                            request_id, expected_members)

    @tool
    def mapgis_prepare_raster_fusion(multispectral: RasterReference, panchromatic: RasterReference,
                                     parameters: FusionParameters, template: dict, request_id: str,
                                     reference: RasterReference | None = None) -> dict:
        from ..raster_fusion import prepare_raster_fusion
        return prepare_raster_fusion(runtime.bridge, multispectral, panchromatic, parameters, template, request_id,
                                     reference)
