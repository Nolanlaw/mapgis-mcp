"""Terrain tool handlers."""
from __future__ import annotations

from typing import Literal

from . import require_opencv
from ..registry.schemas import HAS_OPENCV
from ..transport.primitives import bridge_error

if HAS_OPENCV:
    from ..grid_analysis import SurfaceParameters
    from ..hydrology import HydrologyParameters
    from ..tin_edit import TinEditParameters
    from ..tin_profile import ProfileParameters
    from ..visibility import LineOfSightParameters, ViewshedParameters
else:
    HydrologyParameters = dict
    LineOfSightParameters = dict
    ProfileParameters = dict
    SurfaceParameters = dict
    TinEditParameters = dict
    ViewshedParameters = dict


def register(runtime, tool):
    @tool
    def mapgis_analyze_terrain(file: str, expected_sha256: str, height_field: str,
                               base_height: float | None = None) -> dict:
        from ..terrain import analyze_terrain
        return analyze_terrain(file, expected_sha256, height_field, base_height)

    @tool
    def mapgis_prepare_terrain(file: str, expected_sha256: str, height_field: str, parameters: dict,
                               template: dict, request_id: str) -> dict:
        from ..terrain import prepare_terrain
        if 'height_field' in parameters and parameters['height_field'] != height_field:
            raise bridge_error('TERRAIN_HEIGHT_FIELD_CONFLICT')
        return prepare_terrain(runtime.bridge, file, expected_sha256, parameters | {'height_field': height_field},
                               template, request_id)

    @tool
    def mapgis_native_grid_info(file: str, expected_sha256: str) -> dict:
        from ..native_terrain import native_grid_info
        return native_grid_info(runtime.root, file, expected_sha256)

    @tool
    def mapgis_native_tin_info(file: str, expected_sha256: str, base_height: float | None = None) -> dict:
        from ..native_tin import native_tin_info
        return native_tin_info(runtime.root, file, expected_sha256, base_height)

    @tool
    def mapgis_prepare_tin_edit(file: str, expected_sha256: str,
                                operation: Literal['node.height', 'node.move', 'node.insert', 'node.delete', 'edge.flip', 'constraints.replace'],
                                parameters: TinEditParameters, template: dict, request_id: str) -> dict:
        require_opencv()
        from ..tin_edit import prepare_tin_edit
        return prepare_tin_edit(runtime.bridge, file, expected_sha256, operation, parameters, template, request_id)

    @tool
    def mapgis_prepare_tin_profile(file: str, expected_sha256: str, parameters: ProfileParameters,
                                   template: dict, request_id: str) -> dict:
        require_opencv()
        from ..tin_profile import prepare_tin_profile
        return prepare_tin_profile(runtime.bridge, file, expected_sha256, parameters, template, request_id)

    @tool
    def mapgis_prepare_tin_vectors(file: str, expected_sha256: str,
                                   part: Literal['nodes', 'faces', 'edges'], template: dict,
                                   request_id: str) -> dict:
        from ..native_tin import prepare_tin_vectors
        return prepare_tin_vectors(runtime.bridge, file, expected_sha256, part, template, request_id)

    @tool
    def mapgis_prepare_grid_vectors(file: str, expected_sha256: str, parameters: dict, template: dict,
                                    request_id: str) -> dict:
        from ..grid_vectors import prepare_grid_vectors
        return prepare_grid_vectors(runtime.bridge, file, expected_sha256, parameters, template, request_id)

    @tool
    def mapgis_prepare_grid_analysis(file: str, expected_sha256: str, parameters: SurfaceParameters,
                                     template: dict, request_id: str,
                                     expected_members: dict | None = None) -> dict:
        require_opencv()
        from ..grid_analysis import prepare_grid_analysis
        return prepare_grid_analysis(runtime.bridge, file, expected_sha256, parameters, template, request_id,
                                     expected_members)

    @tool
    def mapgis_prepare_viewshed(file: str, expected_sha256: str, parameters: ViewshedParameters,
                                template: dict, request_id: str, expected_members: dict | None = None) -> dict:
        require_opencv()
        from ..visibility import prepare_viewshed
        return prepare_viewshed(runtime.bridge, file, expected_sha256, parameters, template, request_id,
                                expected_members)

    @tool
    def mapgis_line_of_sight(file: str, expected_sha256: str, parameters: LineOfSightParameters,
                             crs: dict, expected_members: dict | None = None,
                             include_samples: bool = False, include_profile: bool = False) -> dict:
        require_opencv()
        from ..visibility import line_of_sight
        result = line_of_sight(file, expected_sha256, parameters, crs, expected_members)
        if not include_samples:
            result.pop('samples')
        if not include_profile:
            result.pop('profile_features')
        return result

    @tool
    def mapgis_prepare_hydrology(file: str, expected_sha256: str, parameters: HydrologyParameters,
                                 template: dict, request_id: str, expected_members: dict | None = None) -> dict:
        require_opencv()
        from ..hydrology import prepare_hydrology_isolated
        return prepare_hydrology_isolated(runtime.bridge, file, expected_sha256, parameters, template, request_id,
                                          expected_members)
