"""DXF linear units and WT paper-height semantics shared with the SVG handoff."""

import json
import math
import sqlite3
from contextlib import closing
from pathlib import Path

from ..foundation import BridgeError
from ..io.crs_sidecar import explicit_crs


def _unit(crs):
    resolved = explicit_crs(crs)
    if resolved is None:
        return {'metre': 1.0, 'millimetre': 0.001, 'unknown': None}[crs['unit']]
    if (
        not resolved.is_projected
        or len(resolved.axis_info) < 2
        or not math.isclose(
            resolved.axis_info[0].unit_conversion_factor, resolved.axis_info[1].unit_conversion_factor
        )
    ):
        raise BridgeError('DXF_PLANAR_FRAME: use projected or explicitly local linear XY')
    return resolved.axis_info[0].unit_conversion_factor


def _factor(source, target):
    if source is None or target is None:
        if source is not target:
            raise BridgeError(
                'DXF_UNIT_CONTEXT: cannot infer a linear scale between unitless and known units'
            )
        return 1.0
    return source / target


def _creation_scale(root, snapshot):
    """Modern user drawings have a zero scale header. Bind the original
    denominator to an applied creation, both member hashes and the exact path.
    """
    path = snapshot.path
    if path.parent.parent != root / "deliverables/artifacts":
        return None
    ledger = root / "evidence/commands.sqlite3"
    if not ledger.is_file():
        return None
    with closing(sqlite3.connect(ledger.as_uri() + "?mode=ro", uri=True)) as db:
        row = db.execute(
            "SELECT receipt FROM commands WHERE id=? AND state='APPLIED'", (path.parent.name,)
        ).fetchone()
    if row is None:
        return None
    receipt = json.loads(row[0])
    if (
        receipt.get("artifact_type") == "crs.modern_create"
        and Path(receipt["output"]) == path
        and receipt.get("candidate_sha256") == snapshot.blob_sha256
        and receipt.get("sidecar_sha256") == snapshot.sidecar_sha256
    ):
        return receipt.get("map_scale")
    return None


def map_scale(root, snapshot):
    if snapshot.scale is not None:
        return snapshot.scale
    contract = snapshot.crs_contract
    if contract is None:
        return None
    value = contract.get("map_scale")
    if value is None:
        value = _creation_scale(root, snapshot)
    if type(value) in (int, float) and math.isfinite(value) and value > 0:
        return value
    return None


def text_units(crs, denominator, output_unit, factor=1.0):
    """Keep unscaled local heights in the source grid, then apply INSUNITS."""
    paper = (
        denominator is not None
        and crs is not None
        and crs.is_projected
        and all(axis.unit_conversion_factor == 1.0 for axis in crs.axis_info[:2])
    )
    return {
        "map_scale": denominator,
        "text_height_unit": output_unit,
        "text_height_basis": "paper_mm" if paper else "source_model_units",
        "text_height_factor": (denominator / 1000.0 if paper else 1.0) * factor,
    }


def text_height(style, units):
    height = float(style.get("height") or 0) * units["text_height_factor"]
    if not math.isfinite(height) or height <= 0:
        raise BridgeError("DXF_TEXT_HEIGHT")
    return height


def check_text_style(actual, native, units):
    if not math.isclose(actual["height"], text_height(native, units), rel_tol=1e-12) or not math.isclose(
        actual["angle"], native.get("angle") or 0.0, abs_tol=1e-9
    ):
        raise BridgeError("DXF_TEXT_READBACK_DIFF: height or rotation")
