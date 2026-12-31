"""Deterministic vector tasks using GEOS/PROJ, always on a new native branch."""
from __future__ import annotations

import numpy as np
import shapely
from shapely.geometry import shape

from .foundation import BridgeError, json_text, sha
from ._vector_ops import _PROJECT_2D_ERROR, apply_operator, refresh_measures
from .ledger.sqlite_ledger import SQLiteLedger as Bridge
from .creation import prepare_creation
from .io.crs_sidecar import explicit_crs, validate_declared_crs_compatibility


OPERATIONS = {"topology.polygonize","overlay.clip","overlay.difference","geometry.buffer",
              "geometry.simplify","geometry.dissolve","projection.transform","style.classify",
              "topology.node","topology.trim_dangles","topology.snap_grid","correction.affine",
              "geometry.replace","line.split","polygon.split","line.merge",
              "line.reverse","line.offset","line.substring","geometry.densify"}


def prepare_vector_operation(bridge: Bridge, operation_id: str, features: dict, template: dict,
                             parameters: dict, request_id: str, sources: list[dict] | None = None) -> dict:
    return _prepare_vector_operation(bridge, operation_id, features, template, parameters, request_id, sources)


def _projection_shape(geometry):
    # GeoJSON shape() rejects XYZM before the operator can inspect has_z/has_m.
    coords = getattr(geometry, "__geo_interface__", geometry).get("coordinates")
    while isinstance(coords, (tuple, list)) and coords and isinstance(coords[0], (tuple, list)):
        coords = coords[0]
    if isinstance(coords, (tuple, list)) and len(coords) > 2:
        raise BridgeError(_PROJECT_2D_ERROR)
    return shape(geometry)


def _prepare_vector_operation(bridge, operation_id, features, template, parameters, request_id, sources,
                              *, geometries=None):
    """Saved-file callers can reuse the geometries that produced the GeoJSON mappings."""
    if operation_id not in OPERATIONS:
        raise BridgeError("UNKNOWN_VECTOR_OPERATION")
    crs = explicit_crs(template.get("crs",{}))
    if features.get("type") != "FeatureCollection" or not features.get("features"):
        raise BridgeError("Non-empty FeatureCollection required")
    source = features["features"]
    if len({f.get("id") for f in source}) != len(source) or any(not isinstance(f.get("id"),str) for f in source):
        raise BridgeError("FEATURE_ID: unique stable string IDs required")
    if geometries is None:
        parse = _projection_shape if operation_id == "projection.transform" else shape
        geometries = [parse(feature["geometry"]) for feature in source]
    geometries = np.asarray(geometries, dtype=object)
    if (len(geometries) != len(source) or shapely.is_empty(geometries).any()
            or not shapely.is_valid(geometries).all() or not np.isfinite(shapely.bounds(geometries)).all()):
        raise BridgeError("INVALID_GEOMETRY: repair explicitly before operation")
    # features._native_collection supplies the effective WKT (including the
    # hash-bound sidecar). Creation rechecks the entire file and binds it at commit.
    native = template.get("qa", {}).get("native_source", {})
    actual = native.get("crs_wkt") or features.get("effective_crs")
    declared = explicit_crs(parameters.get("source_crs", {})) if operation_id == "projection.transform" else crs
    validate_declared_crs_compatibility(actual, declared, shapely.total_bounds(geometries), allow_unknown=True)
    source_sha256 = sha(json_text(features).encode())
    # Operators replace geometry/style as a whole. Only the record and its
    # property dictionary need independent mutable storage.
    source = [f.copy() for f in source]
    for feature in source:
        if isinstance(feature.get("properties"), dict):
            feature["properties"] = feature["properties"].copy()
    qa = {**template.get("qa",{}),"source_feature_ids":[f["id"] for f in source],"source_count":len(source),
          "units":crs.axis_info[0].unit_name if crs else template["crs"]["unit"],"backend":"GEOS/PROJ; native UI execution is a separate path"}
    distance_ops = {"geometry.buffer", "geometry.simplify", "line.offset", "line.substring", "geometry.densify"}
    if operation_id in distance_ops and crs is None and qa["units"] == "unknown":
        raise BridgeError("KNOWN_DISTANCE_UNIT_REQUIRED: local grid unit is unknown")
    if operation_id in distance_ops | {"topology.polygonize","topology.trim_dangles"} and crs and not crs.is_projected:
        raise BridgeError("PROJECTED_UNITS_REQUIRED: angular coordinates cannot define planar distance/tolerance")
    source = apply_operator(operation_id, source, geometries, parameters, qa, crs)
    if not source:
        raise BridgeError("EMPTY_RESULT: no native file created")
    expanded = []
    for f in source:
        geometry = f["geometry"]
        if geometry["type"] in {"MultiLineString", "MultiPoint"}:
            part_type = geometry["type"].removeprefix("Multi")
            expanded.extend({**f, "id": f["id"] + ":part-" + str(i),
                             "geometry": {"type": part_type, "coordinates": coords}}
                            for i, coords in enumerate(geometry["coordinates"], 1))
        else:
            expanded.append(f)
    if operation_id != "style.classify":
        for feature in expanded:
            refresh_measures(feature)
    collection = {**features, "features": expanded}
    qa["output_count"] = len(expanded)
    provenance={"operation_id":operation_id,"source_sha256":source_sha256,"parameters":parameters}
    return prepare_creation(bridge,collection,{**template,"provenance":provenance,"qa":qa},request_id,sources)
