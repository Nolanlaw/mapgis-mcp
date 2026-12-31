"""MapPlan v1 syntax, typed bindings and execution context."""
from __future__ import annotations

from dataclasses import dataclass
import importlib.util
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, FiniteFloat, JsonValue, StrictBool, StrictInt, model_validator

from ..foundation import BridgeError


VERSION = 'mapgis-plan/v1'
BACKEND_VERSION = 'mapgis-v3-sprint2.1'
BUILTIN_OUTPUTS = {'drc.audit': {'report'}, 'labels.place': {'report'}, 'preview.render': {'preview', 'report'},
                   'work.copy': {'file'}, 'file.patch': {'file', 'report'}, 'native.inspect': {'report'}}
BUILTINS = BUILTIN_OUTPUTS.keys()
AUDIT_OPS = frozenset({'drc.audit', 'mapgis_audit_check'})
VECTORS = {'.wt', '.wl', '.wp'}
Identity = Annotated[str, Field(pattern=r'^[A-Za-z0-9][A-Za-z0-9_.-]{0,79}$')]
Digest = Annotated[str, Field(pattern=r'^[a-f0-9]{64}$')]
Bounds = tuple[FiniteFloat, FiniteFloat, FiniteFloat, FiniteFloat]


class _Model(BaseModel):
    model_config = ConfigDict(extra='forbid')


class PlanInput(_Model):
    role: Identity
    source_file: Annotated[str, Field(min_length=1)] | None = None
    from_node: Identity | None = None
    output_key: Identity | None = None
    expected_sha256: Digest | None = None

    @model_validator(mode='after')
    def check_binding(self):
        if bool(self.source_file) == bool(self.from_node):
            raise ValueError('Specify exactly one of source_file and from_node')
        if self.source_file is not None and (self.output_key is not None or self.expected_sha256 is None):
            raise ValueError('A source_file requires expected_sha256 and has no output_key')
        if self.from_node is not None and self.output_key is None:
            raise ValueError('A from_node binding requires output_key')
        return self


class PlanEffect(_Model):
    read_files: list[str] = Field(default_factory=list)
    spatial_bounds: Bounds | None = None
    exclusive_session: Identity | StrictBool | None = None
    output_role: Identity | None = None
    refresh_region: Bounds | StrictBool | None = None

    @model_validator(mode='after')
    def check_bounds(self):
        for bounds in (self.spatial_bounds, self.refresh_region):
            if isinstance(bounds, tuple) and (bounds[0] > bounds[2] or bounds[1] > bounds[3]):
                raise ValueError('Bounds must be xmin, ymin, xmax, ymax')
        return self


class PlanNode(_Model):
    id: Identity
    op: Annotated[str, Field(pattern=r'^[A-Za-z][A-Za-z0-9_.-]{0,99}$')]
    inputs: list[PlanInput] = Field(default_factory=list)
    params: dict[str, JsonValue] = Field(default_factory=dict)
    effect: PlanEffect = Field(default_factory=PlanEffect)
    cost_hint: Annotated[FiniteFloat, Field(ge=0)] | Literal['low', 'medium', 'high'] | None = None


class MapPlan(_Model):
    schema_version: Literal['mapgis-plan/v1'] = VERSION
    plan_id: Identity
    description: str = ''
    crs: Annotated[str, Field(min_length=1)]
    unit: Annotated[str, Field(min_length=1)]
    scale: Annotated[FiniteFloat, Field(gt=0)]
    seed: StrictInt = 0
    slib_sha256: Digest | None = None
    nodes: Annotated[list[PlanNode], Field(min_length=1)]


def parse_spec(spec) -> MapPlan:
    if isinstance(spec, MapPlan):
        return spec
    if isinstance(spec, dict):
        return MapPlan.model_validate(spec)
    if isinstance(spec, Path) or (isinstance(spec, str) and not spec.lstrip().startswith(('{', '['))
                                 and '\n' not in spec and Path(spec).suffix.lower() in {'.json', '.yaml', '.yml'}):
        spec = Path(spec).read_text(encoding='utf-8-sig')
    try:
        return MapPlan.model_validate_json(spec)
    except ValueError:
        if not isinstance(spec, (str, bytes)) or (spec.decode() if isinstance(spec, bytes) else spec).lstrip().startswith(('{', '[')):
            raise
        if importlib.util.find_spec('yaml') is None:
            raise BridgeError('PLAN_FORMAT: YAML is optional. Submit mapgis-plan/v1 JSON.')
        import yaml
        return MapPlan.model_validate(yaml.safe_load(spec))


@dataclass(frozen=True)
class ResolvedInput:
    role: str
    sha256: str
    output_key: str | None = None
    path: Path | None = None
    sidecar_sha256: str | None = None


@dataclass(frozen=True)
class NodeContext:
    plan: MapPlan
    directory: Path
    root: Path
    cache_key: str
    publisher_epoch: int
