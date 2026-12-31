"""Cartography tool handlers."""
from __future__ import annotations

from pydantic import Field, StrictFloat
from typing import Annotated, Literal


def register(runtime, tool):
    @tool
    def mapgis_system_library_info(folder: str, expected_manifest_sha256: str | None = None,
                                   kind: str | None = None, ids: list[int] | None = None) -> dict:
        from ..symbol_library import system_library_info
        return system_library_info(folder, expected_manifest_sha256, kind, ids)

    @tool
    def mapgis_prepare_system_library(folder: str, expected_manifest_sha256: str, changes: list[dict],
                                      request_id: str) -> dict:
        from ..symbol_library import prepare_system_library
        return prepare_system_library(runtime.bridge, folder, expected_manifest_sha256, changes, request_id)

    @tool
    def mapgis_projection_points(points: list[list[float]], source_crs: dict, target_crs: dict,
                                 allow_unknown_accuracy: bool = False) -> dict:
        from ..cartography import projection_points
        return projection_points(points, source_crs, target_crs, allow_unknown_accuracy)

    @tool
    def mapgis_map_sheets(action: Literal['index', 'decode', 'cover'], parameters: dict,
                          geographic_crs: dict) -> dict:
        from ..map_sheets import map_sheets
        return map_sheets(action, parameters, geographic_crs)

    @tool
    def mapgis_fit_control_transform(model: Literal['translation2d', 'similarity2d', 'affine2d', 'translation3d', 'similarity3d'],
                                     controls: Annotated[list[dict], Field(min_length=1, max_length=1000)],
                                     coordinate_frame: dict,
                                     max_fit_error: Annotated[StrictFloat, Field(gt=0)],
                                     checkpoints: Annotated[list[dict], Field(max_length=1000)] | None = None,
                                     max_checkpoint_error: Annotated[StrictFloat, Field(gt=0)] | None = None,
                                     points: Annotated[list[list[StrictFloat]], Field(max_length=100000)] | None = None,
                                     direction: Literal['forward', 'inverse'] = 'forward') -> dict:
        from ..control_transform import fit_control_transform
        return fit_control_transform(model, controls, coordinate_frame, max_fit_error, checkpoints=checkpoints,
                                     max_checkpoint_error=max_checkpoint_error, points=points, direction=direction)

    @tool
    def mapgis_prepare_map_frame(part: str, parameters: dict, template: dict, request_id: str) -> dict:
        from ..cartography import prepare_map_frame
        return prepare_map_frame(runtime.bridge, part, parameters, template, request_id)
