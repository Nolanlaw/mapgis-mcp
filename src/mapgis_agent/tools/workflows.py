"""CRS, drilling, DBS, private UI and named native workflow routes."""
from __future__ import annotations

from typing import Annotated, Literal

from pydantic import Field


def register(runtime, tool):
    root = runtime.root

    @tool
    def mapgis_prepare_modern_crs(features: dict, template: dict, request_id: str) -> dict:
        from ..creation import prepare_modern_crs_creation
        return prepare_modern_crs_creation(runtime.bridge, features, template, request_id) | {'request_id': request_id}

    @tool
    def mapgis_prepare_drillhole_workflow(sources: dict, coordinate_frame: dict, parameters: dict, request_id: str) -> dict:
        from ..geology_section import prepare_drillhole_workflow
        return prepare_drillhole_workflow(runtime.bridge, sources, coordinate_frame, parameters, request_id) | {'request_id': request_id}

    @tool
    def mapgis_run_ui_macro(session_id: str, steps: list[dict], request_id: str,
                            artifact_checks: list[dict] | None = None, timeout_seconds: float = 4.) -> dict:
        from ..private_control import private_control
        return private_control(runtime.bridge, 'macro', session_id=session_id, request_id=request_id,
            parameters={'steps': steps, 'artifact_checks': artifact_checks or [], 'timeout_seconds': timeout_seconds})

    @tool
    def mapgis_dbs_multisheet_validate(sheets: list[dict]) -> dict:
        from ..dbs_multisheet import validate_multisheet_schema
        return validate_multisheet_schema(sheets)

    @tool
    def mapgis_dbs_multisheet_edge_match(left_sheet: dict, right_sheet: dict, tolerance: float,
            boundary_x_or_y: Literal['x', 'y'] | dict[str, float] | None = None,
            policy: Literal['strict_report', 'midpoint_snap_matching_attrs'] = 'strict_report',
            key_fields: list[str] | dict[str, list[str]] | None = None, output_dir: str | None = None) -> dict:
        from ..dbs_multisheet import edge_match_sheets
        return edge_match_sheets(left_sheet, right_sheet, boundary_x_or_y=boundary_x_or_y, tolerance=tolerance,
                                 policy=policy, key_fields=key_fields or (), root=root, output_dir=output_dir)

    @tool
    def mapgis_dbs_multisheet_build(library_id: str, sheets: list[dict], tolerance: float = 0.,
                                    key_fields: list[str] | dict[str, list[str]] | None = None) -> dict:
        from ..dbs_multisheet import build_multisheet_library
        return build_multisheet_library(root, library_id, sheets, tolerance=tolerance, key_fields=key_fields or ())

    @tool
    def mapgis_dbs_multisheet_window(library_id: str, bbox: list[float], output_dir: str) -> dict:
        from ..dbs_multisheet import export_multisheet_window
        return export_multisheet_window(root, library_id, bbox, output_dir)

    @tool
    def mapgis_probe_native_l2(format: Literal['4x', '5x'],
            parameter_block_hex: Annotated[str, Field(pattern='^(?:[0-9A-Fa-f]{66}|[0-9A-Fa-f]{112})$',
                                                       examples=['010000803f'+'00'*28])]) -> dict:
        from ..native_l2 import probe_native_l2
        return probe_native_l2(root, format, parameter_block_hex)

    @tool
    def mapgis_normalize_survey_wt(source_path: str, output_path: str, expected_sha256: str | None = None,
                                   map_scale: float | None = None) -> dict:
        from ..native_l2 import normalize_survey_wt_header
        output = runtime.bridge.destination_path(root/output_path)
        return normalize_survey_wt_header(root/source_path, output, expected_sha256=expected_sha256,
                                          map_scale=map_scale, root=root)
