"""Input contracts shared by the native DXF routes."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictFloat, StrictInt

from ..cad_text import FontBinding

UNITS = {
    'unitless': (0, None),
    'inch': (1, 0.0254),
    'foot': (2, 0.3048),
    'millimetre': (4, 0.001),
    'centimetre': (5, 0.01),
    'metre': (6, 1.0),
}
Unit = Literal['unitless', 'inch', 'foot', 'millimetre', 'centimetre', 'metre']
KINDS = {
    'POINT': 'point',
    'TEXT': 'point',
    'MTEXT': 'point',
    'LINE': 'line',
    'LWPOLYLINE': 'line',
    'POLYLINE': 'line',
    'ARC': 'line',
    'CIRCLE': 'line',
    'ELLIPSE': 'line',
    'SPLINE': 'line',
    'HATCH': 'polygon',
}


class DxfSource(BaseModel):
    model_config = ConfigDict(extra='forbid')
    file: str
    expected_sha256: str
    layer: str | None = None


class DxfExportParameters(BaseModel):
    model_config = ConfigDict(extra='forbid')
    name: str
    crs: dict
    units: Unit
    colors: dict[str, list[StrictInt]] = Field(default_factory=dict)
    font: str = 'simsun.ttf'


class DxfImportParameters(BaseModel):
    model_config = ConfigDict(extra='forbid', allow_inf_nan=False)
    kind: Literal['point', 'line', 'polygon']
    layers: list[str] = Field(min_length=1, max_length=1000)
    source_units: Unit
    curve_tolerance: StrictFloat | None = Field(default=None, gt=0)
    restore_bound_metadata: bool = True
    layout: str = Field(default='Model', min_length=1)
    expand_blocks: StrictBool = False
    paper_coordinate_units_confirmed: StrictBool = False
    max_expanded_entities: StrictInt = Field(default=200000, ge=1, le=200000)
    max_block_depth: StrictInt = Field(default=16, ge=1, le=32)
    apply_block_clipping: StrictBool = False
    compose_viewports: StrictBool = False
    viewport_model_layers: list[str] | None = Field(default=None, min_length=1, max_length=1000)
    text_mode: Literal['native', 'outline'] = 'native'
    font_bindings: list[FontBinding] | None = Field(default=None, min_length=1, max_length=100)
