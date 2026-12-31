"""Scan tool handlers."""
from __future__ import annotations

from pydantic import StrictInt

from . import require_opencv
from ..registry.schemas import HAS_OPENCV

if HAS_OPENCV:
    from ..seed_following import SeedTraceParameters
else:
    SeedTraceParameters = dict


def register(runtime, tool):
    @tool
    def mapgis_seed_trace(scan_id: str, window_id: str, expected_window_sha256: str,
                          parameters: SeedTraceParameters, decisions: list[str] | None = None,
                          expected_graph_sha256: str | None = None,
                          stop_after_segments: StrictInt | None = None) -> dict:
        require_opencv()
        from ..seed_following import seed_trace
        return seed_trace(runtime.raster, scan_id, window_id, expected_window_sha256, parameters, decisions,
                          expected_graph_sha256, stop_after_segments)

    @tool
    def mapgis_register_scan(source: str, request_id: str) -> dict:
        return runtime.raster.register_scan(source, request_id)

    @tool
    def mapgis_scan_window(scan_id: str, window: list[int], request_id: str, max_dimension: int = 2048) -> dict:
        return runtime.raster.render_window(scan_id, window, request_id, max_dimension)

    @tool
    def mapgis_prepare_georeference(scan_id: str, crs: dict, gcps: list[dict], request_id: str,
                                    checkpoints: list[dict] | None = None, max_error: float = 1.0,
                                    pixel_frame: str = 'source',
                                    pixel_to_source: list[float] | None = None) -> dict:
        return runtime.raster.prepare_georeference(scan_id, crs, gcps, request_id, checkpoints, max_error,
                                                   pixel_frame, pixel_to_source)

    @tool
    def mapgis_write_georeferenced_window(scan_id: str, window_id: str, georeference_id: str,
                                          request_id: str) -> dict:
        from ..raster import write_georeferenced_window
        return write_georeferenced_window(runtime.raster, scan_id, window_id, georeference_id, request_id)

    @tool
    def mapgis_extract_candidates(scan_id: str, window_id: str, config: dict, request_id: str) -> dict:
        require_opencv()
        from ..candidates import extract_candidates
        return extract_candidates(runtime.raster, scan_id, window_id, config, request_id)

    @tool
    def mapgis_match_scan_windows(source: dict, reference: dict, parameters: dict, request_id: str) -> dict:
        from ..scan_match import match_scan_windows
        return match_scan_windows(runtime.raster, source, reference, parameters, request_id)

    @tool
    def mapgis_trace_scan(scan_id: str, window_id: str, config: dict, request_id: str) -> dict:
        from ..seed_trace import trace_scan
        return trace_scan(runtime.raster, scan_id, window_id, config, request_id)

    @tool
    def mapgis_merge_candidate_tiles(scan_id: str, tiles: list[dict], request_id: str,
                                     georeference_id: str | None = None, simplify_px: float = 0) -> dict:
        require_opencv()
        from ..candidates import merge_candidate_tiles
        return merge_candidate_tiles(runtime.raster, scan_id, tiles, request_id, georeference_id, simplify_px)
