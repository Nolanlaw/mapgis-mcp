"""Borehole tool handlers."""
from __future__ import annotations

from pydantic import Field, StrictBool, StrictFloat
from typing import Annotated


def register(runtime, tool):
    @tool
    def mapgis_borehole_trajectory(survey: Annotated[list[dict], Field(min_length=2, max_length=10000)],
                                   collar: dict, coordinate_frame: dict,
                                   query_mds: Annotated[list[StrictFloat], Field(max_length=100000)] | None = None,
                                   course_length: Annotated[StrictFloat, Field(gt=0)] = 30.0) -> dict:
        from ..borehole import borehole_trajectory
        return borehole_trajectory(survey, collar, coordinate_frame, query_mds=query_mds,
                                   course_length=course_length)

    @tool
    def mapgis_apparent_dip(dip_direction: Annotated[StrictFloat, Field(ge=0, lt=360)],
                            dip: Annotated[StrictFloat, Field(ge=0, le=90)],
                            section_azimuth: Annotated[StrictFloat, Field(ge=0, lt=360)]) -> dict:
        from ..borehole import apparent_dip
        return apparent_dip(dip_direction, dip, section_azimuth)

    @tool
    def mapgis_read_borehole_workbook(file: str, expected_sha256: str, tables: dict,
                                      coordinate_frame: dict, sort_by_depth: StrictBool = False) -> dict:
        from ..borehole_tables import read_borehole_workbook
        return read_borehole_workbook(file, expected_sha256, tables, coordinate_frame, sort_by_depth=sort_by_depth)

    @tool
    def mapgis_prepare_borehole_chart(data: dict, parameters: dict, template: dict, request_id: str) -> dict:
        from ..borehole_charts import prepare_borehole_chart
        return prepare_borehole_chart(runtime.bridge, data, parameters, template, request_id)
