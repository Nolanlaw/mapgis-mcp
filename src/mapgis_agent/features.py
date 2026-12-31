"""Bridge saved native geometry into the existing GEOS/PROJ tools."""
from __future__ import annotations

from bisect import bisect_left
from pathlib import Path
from typing import Literal

import pandas as pd
from shapely.geometry import mapping

from .comparison import _safe_scalar
from .foundation import BridgeError, scalar
from .ledger.sqlite_ledger import SQLiteLedger as Bridge
from .creation import PARAMS, TYPES
from .point_primitives import style_fields
from .snapshot import read_snapshot
from .vector import _prepare_vector_operation


def _rows(frame, indices, fields=None):
    # Match the common row dtype of Series.items() (notably mixed int/float
    # tables) so the serialized source and its provenance hash stay identical.
    selected = frame if len(indices) == len(frame) else frame.take(indices)
    if fields is not None:
        selected = selected[fields]
    return selected.to_numpy().tolist()


def _style_rows(reader, indices):
    """Batched equivalent of _extract_style for increasing active row positions."""
    start = 0
    for name in ("point_params", "line_params", "polygon_params"):
        frame = getattr(reader, name, None)
        if frame is None or frame.empty:
            continue
        end = bisect_left(indices, len(frame), lo=start)
        if end == start:
            continue
        columns = frame.columns
        point = name == "point_params"
        kind_index = columns.get_loc("point_type") if point and "point_type" in columns else None
        fields = {}
        for values in _rows(frame, indices[start:end]):
            kind = values[kind_index] if kind_index is not None else None
            if kind not in fields:
                allowed = style_fields(pd.Series(values, index=columns)) if point else set(columns)
                fields[kind] = [(i, str(k)) for i, k in enumerate(columns) if k in allowed]
            style = {key: value for i, key in fields[kind]
                     if (value := _safe_scalar(values[i])) is not None}
            if kind in (2, 3):
                for key in ("point_type", "color", "layer", "border_color", "filled"):
                    if key in style:
                        style[key] = int(style[key])
            yield style
        start = end
        if start == len(indices):
            return
    for _ in range(start, len(indices)):
        yield {}


def _geometry(geom, mode):
    if mode == "full":
        return mapping(geom)
    if geom.is_empty:
        return None
    if mode == "bbox":
        return list(geom.bounds)
    center = geom.centroid
    return [center.x, center.y]


def _read_page(file, expected_sha256, record_ids, offset, limit, *, fields=None,
               geometry_mode="full", include_style=True, compact=False, summary_only=False):
    """Read one selection. Keep the original GEOS inputs for local vector operations."""
    snapshot = read_snapshot(file)
    if snapshot.blob_sha256 != expected_sha256:
        raise BridgeError("STALE_SOURCE: inspect the current native file first")
    ids = snapshot.ids
    if record_ids is not None and (
            not record_ids or any(type(rid) is not int for rid in record_ids)
            or len(record_ids) != len(set(record_ids)) or any(rid not in snapshot.id_to_row for rid in record_ids)):
        raise BridgeError("RECORD_IDS: unique active physical record IDs required")
    if record_ids is None:
        indices = range(len(ids))
    else:
        indices = sorted(snapshot.id_to_row[rid] for rid in record_ids)
    selected_count = len(indices)
    if fields is not None:
        if not isinstance(fields, list) or not all(isinstance(k, str) for k in fields):
            raise BridgeError("INVALID_FIELD: expected a list of field names")
        for field in fields:
            if field not in snapshot.attr_columns:
                raise BridgeError(f"INVALID_FIELD: {field}")
    columns = list(snapshot.attr_columns) if fields is None else fields
    effective_crs = snapshot.effective_crs
    source = {"path": str(snapshot.path), "sha256": snapshot.blob_sha256, "native_type": snapshot.shape_type}
    if summary_only or compact:
        source.update(selected_count=selected_count, crs_epsg=effective_crs.to_epsg() if effective_crs else None)
    if summary_only:
        source.update(bounds=[scalar(v) for v in snapshot.bbox], fields=columns)
        return {"source": source, "count": selected_count, "returned": 0, "next_offset": None,
                "summary_only": True, "sample_record_ids": [int(ids[i]) for i in indices[:10]],
                "native_reopen": "NOT_VERIFIED_BY_FILE_READ"}, None

    indices = indices[offset:] if limit is None else indices[offset:offset + limit]
    next_offset = offset + len(indices)
    paging = {"count": selected_count, "returned": len(indices),
              "next_offset": next_offset if next_offset < selected_count else None,
              "native_reopen": "NOT_VERIFIED_BY_FILE_READ"}
    physical_ids = [int(ids[i]) for i in indices]
    reader = snapshot.readonly_reader_facade()
    rows = _rows(reader.data, indices, fields)
    geometries = [snapshot.geometries[i] for i in indices] if geometry_mode != "none" else None
    if compact:
        result = {"format": "compact_columnar", "source": source, "columns": columns, "ids": physical_ids,
                  "rows": [[scalar(value) for value in row] for row in rows], **paging}
        if geometries is not None:
            result.update(geometry_mode=geometry_mode, geometries=[_geometry(g, geometry_mode) for g in geometries])
        if include_style:
            result["styles"] = list(_style_rows(reader, indices))
        if snapshot.shape_type == "POINT":
            texts = [snapshot.annotation_text(rid) for rid in physical_ids]
            if any(texts):
                result["texts"] = texts
        return result, geometries

    styles = _style_rows(reader, indices) if include_style else None
    features = []
    for pos, (rid, values) in enumerate(zip(physical_ids, rows, strict=True)):
        geometry = _geometry(geometries[pos], geometry_mode) if geometries is not None else None
        feature = {"type": "Feature", "id": str(rid), "geometry": geometry,
                   "properties": {k: scalar(v) for k, v in zip(columns, values)}}
        if styles is not None:
            feature["style"] = next(styles)
        if snapshot.shape_type == "POINT":
            text = snapshot.annotation_text(rid)
            if text is not None:
                feature["text"] = text
        features.append(feature)
    source.update(physical_record_ids=physical_ids, selected_count=selected_count,
                  crs_wkt=effective_crs.to_wkt() if effective_crs else None,
                  coordinate_units="REQUIRE_EXPLICIT_SOURCE_CONTEXT",
                  identity="physical slots; attribute ID may repeat")
    if (contract := snapshot.crs_contract) is not None:
        source["crs_sidecar"] = contract
    if snapshot.shape_type == "POINT" and reader.point_params["point_type"].isin([2, 3]).any():
        source['geometry_semantics']='WT circle/arc records use Point centres plus exact radius_mm/angle style parameters; a centre is not the curve footprint'
    collection = {"type": "FeatureCollection", "features": features}
    return {"source": source, "collection": collection, **paging}, geometries


def _native_collection(file: str, expected_sha256: str, record_ids: list[int] | None,
                       offset: int = 0, limit: int | None = None, *, include_geometries=False):
    result, geometries = _read_page(file, expected_sha256, record_ids, offset, limit)
    collection, source = result["collection"], result["source"]
    if include_geometries:
        return collection, source, geometries
    return collection, source


def read_features(file: str, expected_sha256: str, record_ids: list[int] | None = None,
                  offset: int = 0, limit: int = 100, fields: list[str] | None = None,
                  geometry_mode: Literal["full", "bbox", "centroid", "none"] = "full",
                  include_style: bool = True, compact: bool = False, summary_only: bool = False) -> dict:
    if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 100:
        raise BridgeError("PAGING: offset >= 0 and limit 1..100 must be integers")
    if not isinstance(geometry_mode, str) or geometry_mode not in ("full", "bbox", "centroid", "none"):
        raise BridgeError("INVALID_GEOMETRY_MODE")
    if any(type(flag) is not bool for flag in (include_style, compact, summary_only)):
        raise BridgeError("INVALID_TOOL_ARGUMENTS: expected boolean feature options")
    result, _ = _read_page(file, expected_sha256, record_ids, offset, limit, fields=fields,
                           geometry_mode=geometry_mode, include_style=include_style,
                           compact=compact, summary_only=summary_only)
    return result


def prepare_file_operation(bridge: Bridge, operation_id: str, file: str, expected_sha256: str,
                           template: dict, parameters: dict, request_id: str,
                           record_ids: list[int] | None = None) -> dict:
    collection, source, geometries = _native_collection(file, expected_sha256, record_ids, include_geometries=True)
    if any(f['style'].get('point_type') in (2,3) for f in collection['features']):
        raise BridgeError('PARAMETRIC_GEOMETRY: this GEOS operation would use only WT circle/arc centres; use native subset/transform or an explicit curve conversion')
    parameters = parameters.copy()
    roles = parameters.pop("role_by_record", {})
    allowed_roles = {"boundary", "fault", "contour", "annotation", "protected", "dyke"}
    valid_ids = {f["id"] for f in collection["features"]} if isinstance(roles, dict) and roles else set()
    if not isinstance(roles, dict) or any(k not in valid_ids or not isinstance(v, str) or v not in allowed_roles
                                          for k, v in roles.items()):
        raise BridgeError("SOURCE_ROLES: explicit selected physical IDs and supported line roles required")
    output_kind = TYPES.get(Path(template.get("name", "")).suffix.lower())
    for feature in collection["features"]:
        if feature["id"] in roles:
            feature["properties"]["role"] = roles[feature["id"]]
        # A buffer, for example, needs area styles rather than point parameters.
        feature["style"] = ({k: v for k, v in feature["style"].items() if k in PARAMS[output_kind]}
                            if output_kind == source["native_type"] else {})
        if output_kind != "POINT":
            feature.pop("text", None)
    template = {**template, "qa": {**template.get("qa", {}), "native_source": source,
                                  "native_auxiliary_sections_copied": False,
                                  "result_kind": "new derived file; source stays unchanged"}}
    return _prepare_vector_operation(bridge, operation_id, collection, template, parameters, request_id,
        [{'file':source['path'],'sha256':source['sha256']}], geometries=geometries)
