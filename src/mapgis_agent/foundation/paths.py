from pathlib import Path
import re

from .exceptions import BridgeError


def owned_path(root: str | Path, value: str | Path) -> Path:
    path = Path(value).resolve(strict=True)
    if not any(path.is_relative_to(Path(root).resolve() / d) for d in ("work", "deliverables")):
        raise BridgeError("Writes require a project-owned work copy")
    if not path.is_file():
        raise BridgeError("Expected a native vector file")
    return path

def destination_path(root: str | Path, value: str | Path) -> Path:
    """Resolve a new task artifact without following a junction out of root."""
    path = Path(value).resolve()
    if not any(path.is_relative_to(Path(root).resolve() / d) for d in ("work", "deliverables")):
        raise BridgeError("Writes require a project-owned destination")
    return path

def validate_request_id(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}", value):
        raise BridgeError("request_id must be 1-80 ASCII letters, digits, _ or -")
    return value
