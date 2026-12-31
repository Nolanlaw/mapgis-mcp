"""Spatial tool handlers."""
from __future__ import annotations

from ..spatial_summary import SpatialSource, SummaryParameters


def register(runtime, tool):
    @tool
    def mapgis_spatial_query(left: dict, right: dict, parameters: dict, offset: int = 0,
                             limit: int = 1000) -> dict:
        from ..spatial import spatial_query
        return spatial_query(left, right, parameters, offset, limit)

    @tool
    def mapgis_polygon_overlay(left: dict, right: dict, parameters: dict) -> dict:
        from ..spatial import polygon_overlay
        return polygon_overlay(left, right, parameters)

    @tool
    def mapgis_prepare_spatial_summary(left: SpatialSource, right: SpatialSource,
                                       parameters: SummaryParameters, request_id: str) -> dict:
        from ..spatial_summary import prepare_spatial_summary
        return prepare_spatial_summary(runtime.bridge, left.model_dump(), right.model_dump(), parameters,
                                       request_id)
