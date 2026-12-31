import json
from typing import Any


def json_text(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def strict_json_text(obj: Any) -> str:
    """Keep the legacy obj keyword and reject non-finite numbers in request hashes."""
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, allow_nan=False)


def compact_json_bytes(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
