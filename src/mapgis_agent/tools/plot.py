"""Plot tool handlers."""
from __future__ import annotations

from . import require_opencv


def register(runtime, tool):
    @tool
    def mapgis_prepare_project_plot(file: str, expected_sha256: str, view: dict, request_id: str,
                                    system_library: dict | None = None) -> dict:
        from ..native_project import prepare_project_plot
        return prepare_project_plot(runtime.bridge, file, expected_sha256, view, request_id, system_library)

    @tool
    def mapgis_prepare_map_series(file: str, expected_sha256: str, parameters: dict, request_id: str) -> dict:
        from ..map_series import prepare_map_series
        return prepare_map_series(runtime.bridge, file, expected_sha256, parameters, request_id)

    @tool
    def mapgis_prepare_plot_export(file: str, expected_sha256: str, parameters: dict, request_id: str) -> dict:
        from ..plot_export import prepare_plot_export
        return prepare_plot_export(runtime.bridge, file, expected_sha256, parameters, request_id)

    @tool
    def mapgis_prepare_native_plot(layers: list[dict], view: dict, request_id: str,
                                   system_library: dict | None = None) -> dict:
        require_opencv()
        from ..native_plot import prepare_native_plot
        return prepare_native_plot(runtime.bridge, layers, view, request_id, system_library)
