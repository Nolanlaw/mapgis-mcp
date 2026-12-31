"""Verify a saved EPS against the requested physical page without loading a renderer."""
import math
from pathlib import Path
import re

from ..foundation import BridgeError, sha


def validate_eps(path: Path, paper: list[float]) -> dict:
    blob = path.read_bytes()
    if not blob.startswith(b'%!PS-Adobe-3.0 EPSF-3.0') or not blob.rstrip().endswith(b'%%EOF'):
        raise BridgeError('EPS_INCOMPLETE: native EPS header/footer missing')
    match = re.search(rb'%%HiResBoundingBox:\s*([\d.-]+)\s+([\d.-]+)\s+([\d.-]+)\s+([\d.-]+)', blob[:4096])
    if not match:
        raise BridgeError('EPS_PAGE: missing native physical bounds')
    box = [float(x) for x in match.groups()]
    if (any(not math.isfinite(v) for v in box)
            or abs(box[0]) > 0.01 or abs(box[1]) > 0.01
            or any(abs(box[i + 2] - paper[i] * 72 / 25.4) > 0.03 for i in range(2))):
        raise BridgeError('EPS_PAGE: native page differs from requested paper_mm')
    return {'sha256': sha(blob), 'bytes': len(blob), 'hires_bounding_box_pt': box,
            'native_eps_header_and_eof': True}
