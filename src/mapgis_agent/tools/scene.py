"""Scene tool handlers."""
from __future__ import annotations

from ..scene_annotations import AnnotationOverlayInput
from ..scene_flight import FlightParameters
from ..scene_lines import LineOverlayInput
from ..scene_regions import RegionOverlayInput
from ..tin_flight import TinFlightParameters
from . import require_opencv
from ..registry.schemas import HAS_OPENCV

if HAS_OPENCV:
    from ..native_scene import SceneParameters
    from ..scene_texture import TextureInput
    from ..tin_lines import TinLineOverlayInput
    from ..tin_scene import TinSceneParameters
else:
    SceneParameters = dict
    TextureInput = dict
    TinLineOverlayInput = dict
    TinSceneParameters = dict


def register(runtime, tool):
    @tool
    def mapgis_prepare_native_tin_scene(operation: str, file: str, expected_sha256: str,
                                        parameters: TinSceneParameters, template: dict, request_id: str,
                                        expected_members: dict | None = None,
                                        texture: TextureInput | None = None, remove_texture: bool = False,
                                        line_overlay: TinLineOverlayInput | None = None,
                                        remove_line_overlay: bool = False,
                                        flight: TinFlightParameters | None = None) -> dict:
        require_opencv()
        from ..tin_scene import prepare_native_tin_scene
        return prepare_native_tin_scene(runtime.bridge, operation, file, expected_sha256, parameters, template,
                                        request_id, expected_members, texture, remove_texture, line_overlay,
                                        remove_line_overlay, flight)

    @tool
    def mapgis_prepare_native_scene(operation: str, file: str, expected_sha256: str,
                                    parameters: SceneParameters, template: dict, request_id: str,
                                    expected_members: dict | None = None,
                                    texture: TextureInput | None = None, remove_texture: bool = False,
                                    line_overlay: LineOverlayInput | None = None,
                                    remove_line_overlay: bool = False,
                                    flight: FlightParameters | None = None,
                                    annotations: AnnotationOverlayInput | None = None,
                                    remove_annotations: bool = False,
                                    region_overlay: RegionOverlayInput | None = None,
                                    remove_region_overlay: bool = False) -> dict:
        require_opencv()
        from ..native_scene import prepare_native_scene
        return prepare_native_scene(runtime.bridge, operation, file, expected_sha256, parameters, template,
                                    request_id, expected_members, texture, remove_texture, line_overlay,
                                    remove_line_overlay, flight, annotations, remove_annotations, region_overlay,
                                    remove_region_overlay)
