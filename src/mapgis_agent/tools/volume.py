"""Volume tool handlers."""
from __future__ import annotations

from pydantic import Field, StrictBool, StrictInt
from typing import Annotated, Literal

from ..volume import VolumeGridParameters, VolumeImportParameters, VolumeSliceParameters
from ..volume_plot import VolumePlotParameters


def register(runtime, tool):
    @tool
    def mapgis_volume_source_info(file: str, expected_sha256: str, native_reopen: StrictBool = False,
                                  statistics_policy: Literal['strict', 'report_discrepancies'] = 'strict',
                                  encoding_policy: Literal['linear_only', 'stored', 'physical'] = 'linear_only') -> dict:
        from ..volume import volume_source_info
        return volume_source_info(runtime.root, file, expected_sha256, native_reopen, statistics_policy,
                                  encoding_policy)

    @tool
    def mapgis_read_volume(file: str, expected_sha256: str, offset: Annotated[StrictInt, Field(ge=0)] = 0,
                           limit: Annotated[StrictInt, Field(ge=1, le=1000)] = 1000,
                           statistics_policy: Literal['strict', 'report_discrepancies'] = 'strict',
                           encoding_policy: Literal['linear_only', 'stored', 'physical'] = 'linear_only') -> dict:
        from ..volume import read_volume_samples
        return read_volume_samples(file, expected_sha256, offset, limit, statistics_policy, encoding_policy)

    @tool
    def mapgis_prepare_volume_import(file: str, expected_sha256: str, parameters: VolumeImportParameters,
                                     template: dict, request_id: str) -> dict:
        from ..volume import prepare_volume_import
        return prepare_volume_import(runtime.bridge, file, expected_sha256, parameters, template, request_id)

    @tool
    def mapgis_prepare_volume_grid(file: str, expected_sha256: str, parameters: VolumeGridParameters,
                                   template: dict, request_id: str) -> dict:
        from ..volume import prepare_volume_grid
        return prepare_volume_grid(runtime.bridge, file, expected_sha256, parameters, template, request_id)

    @tool
    def mapgis_prepare_volume_slice(file: str, expected_sha256: str, parameters: VolumeSliceParameters,
                                    template: dict, request_id: str) -> dict:
        from ..volume import prepare_volume_slice
        return prepare_volume_slice(runtime.bridge, file, expected_sha256, parameters, template, request_id)

    @tool
    def mapgis_prepare_volume_plot(file: str, expected_sha256: str, parameters: VolumePlotParameters,
                                   template: dict, request_id: str) -> dict:
        from ..volume_plot import prepare_volume_plot
        return prepare_volume_plot(runtime.bridge, file, expected_sha256, parameters, template, request_id)
