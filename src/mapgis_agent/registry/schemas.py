"""Static input schemas shared by discovery, MCP and the SDK."""
from functools import cache
from importlib.util import find_spec
import json
from pathlib import Path

_GENERATED = Path(__file__).with_name('generated')
HAS_OPENCV = find_spec('cv2') is not None


@cache
def legacy_manifest() -> dict[str, dict]:
    profile = 'full' if HAS_OPENCV else 'core'
    return json.loads((_GENERATED / f'legacy.{profile}.json').read_bytes())


@cache
def internal_manifest() -> dict[str, dict]:
    return json.loads((_GENERATED / 'internal.json').read_bytes())


@cache
def registered_input_schemas() -> dict[str, dict]:
    """Legacy input schema index. Treat these cached definitions as read-only."""
    return {name: row['parameters'] for name, row in legacy_manifest().items()}


def tool_spec(name: str) -> dict | None:
    return legacy_manifest().get(name) or internal_manifest().get(name)


def input_schema(name: str) -> dict | None:
    spec = tool_spec(name)
    return spec['parameters'] if spec else None
