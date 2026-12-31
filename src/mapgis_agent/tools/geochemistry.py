"""Geochemistry tool handlers."""
from __future__ import annotations

from ..assay_qa import AssayQAParameters
from ..geochemistry_combination import CombinationParameters, ElementAnomaly
from ..geochemistry_statistics import BackgroundParameters
from ..sample_numbering import SedimentNumberingParameters, SoilGridParameters
from ..spatial_summary import SpatialSource


def register(runtime, tool):
    @tool
    def mapgis_prepare_geochemistry(file: str, expected_sha256: str, parameters: dict, request_id: str) -> dict:
        from ..geochemistry import prepare_geochemistry
        return prepare_geochemistry(runtime.bridge, file, expected_sha256, parameters, request_id)

    @tool
    def mapgis_prepare_geochemistry_statistics(file: str, expected_sha256: str,
                                               parameters: BackgroundParameters, request_id: str) -> dict:
        from ..geochemistry_statistics import prepare_statistics
        return prepare_statistics(runtime.bridge, file, expected_sha256, parameters, request_id)

    @tool
    def mapgis_prepare_assay_qa(file: str, expected_sha256: str, parameters: AssayQAParameters,
                                request_id: str) -> dict:
        from ..assay_qa import prepare_assay_qa
        return prepare_assay_qa(runtime.bridge, file, expected_sha256, parameters, request_id)

    @tool
    def mapgis_prepare_geochemistry_combination(samples: SpatialSource, elements: list[ElementAnomaly],
                                                parameters: CombinationParameters, template: dict,
                                                request_id: str) -> dict:
        from ..geochemistry_combination import prepare_combination
        return prepare_combination(runtime.bridge, samples, elements, parameters, template, request_id)

    @tool
    def mapgis_prepare_soil_sampling_grid(file: str, expected_sha256: str, parameters: SoilGridParameters,
                                          template: dict, request_id: str) -> dict:
        from ..sample_numbering import prepare_soil_grid
        return prepare_soil_grid(runtime.bridge, file, expected_sha256, parameters, template, request_id)

    @tool
    def mapgis_prepare_sediment_sample_numbering(file: str, expected_sha256: str,
                                                 parameters: SedimentNumberingParameters, template: dict,
                                                 request_id: str) -> dict:
        from ..sample_numbering import prepare_sediment_numbering
        return prepare_sediment_numbering(runtime.bridge, file, expected_sha256, parameters, template, request_id)
