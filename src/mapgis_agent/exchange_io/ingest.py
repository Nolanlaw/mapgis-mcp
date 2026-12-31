"""Validate input identities and coordinate frames before native creation."""

from __future__ import annotations

import json
import math
from pathlib import Path

import geopandas as gpd
import pandas as pd
import pyogrio
from shapely.geometry import mapping

from ..creation import PARAMS, TYPES, prepare_creation
from ..foundation import BridgeError, file_sha256, safe_scalar, sha
from ..io.crs_sidecar import explicit_crs
from ..ledger.sqlite_ledger import SQLiteLedger as Bridge
from .source import _input_members


def _template(template):
    name = template.get("name", "")
    if (
        not name
        or Path(name).name != name
        or any(c in name for c in '/\\:<>"|?*')
        or name.rstrip(". ") != name
    ):
        raise BridgeError("INVALID_NAME: provide a filename, not a path")
    kind = TYPES.get(Path(name).suffix.lower())
    if kind is None:
        raise BridgeError("INVALID_EXTENSION: WT/WL/WP required")

    crs = explicit_crs(template.get("crs", {}))
    scale = template.get("map_scale")
    if (
        isinstance(scale, bool)
        or not isinstance(scale, (int, float))
        or not math.isfinite(scale)
        or scale <= 0
    ):
        raise BridgeError("EXPLICIT_SCALE: positive map_scale denominator required")
    return kind, crs


def _read_frame(path, blob, layer):
    format_type = {".geojson": "GeoJSON", ".json": "GeoJSON", ".gpkg": "GPKG", ".shp": "SHP"}[
        path.suffix.lower()
    ]
    if format_type == "GPKG":
        layers = pyogrio.list_layers(path)
        layer_names = [row[0] for row in layers]
        if not layer_names:
            raise BridgeError("EMPTY_GPKG: no layers found in GPKG")
        if layer is None:
            if len(layer_names) > 1:
                raise BridgeError(
                    f"AMBIGUOUS_GPKG_LAYERS: multiple layers found in GPKG ({layer_names}); specify layer explicitly"
                )
            layer = layer_names[0]
        else:
            if layer not in layer_names:
                raise BridgeError(f"LAYER_NOT_FOUND: layer '{layer}' not found in GPKG layers {layer_names}")

    raw_feature_ids: list[str | None] = []
    if format_type == "GeoJSON":
        try:
            raw_data = json.loads(blob.decode("utf-8"))
            if raw_data.get("type") == "FeatureCollection":
                for f in raw_data.get("features", []):
                    fid = f.get("id")
                    raw_feature_ids.append(None if fid is None else str(fid))
        except Exception as exc:
            raise BridgeError(f"INVALID_GEOJSON: {exc}") from exc
        defined = [f for f in raw_feature_ids if f is not None]
        if len(defined) != len(set(defined)):
            raise BridgeError("CONFLICTING_IDENTITIES: duplicate feature ids found in GeoJSON")

    gdf = gpd.read_file(path, layer=layer)
    if len(gdf) == 0:
        raise BridgeError("EMPTY_DATASET: no features found in input file")
    return gdf, _feature_ids(gdf, raw_feature_ids)


def _feature_ids(gdf, raw_feature_ids):
    values = gdf["id"].tolist() if "id" in gdf else [None] * len(gdf)
    feature_ids = []
    for idx, value in enumerate(values):
        fid = raw_feature_ids[idx] if idx < len(raw_feature_ids) else None
        if fid is None:
            fid = f"import-{idx + 1}" if pd.isna(value) else str(value)
        feature_ids.append(fid)
    if len(feature_ids) != len(set(feature_ids)):
        raise BridgeError("CONFLICTING_IDENTITIES: duplicate feature IDs found")
    return feature_ids


def _validate_geometry(gdf, feature_ids, kind, multipart):
    expected_types = {
        "POINT": {"Point"},
        "LINE": {"LineString"},
        "POLYGON": {"Polygon", "MultiPolygon"},
    }[kind]

    for idx, g in enumerate(gdf.geometry):
        if g is None or g.is_empty:
            raise BridgeError(f"INVALID_GEOMETRY: feature {feature_ids[idx]} has empty geometry")
        if not g.is_valid:
            raise BridgeError(f"INVALID_GEOMETRY: feature {feature_ids[idx]} has invalid geometry")
        if g.has_z or getattr(g, "has_m", False):
            raise BridgeError("NATIVE_2D_REQUIRED: explicit projection of Z/M before creating 6.x vectors")
        if not all(math.isfinite(c) for c in g.bounds):
            raise BridgeError("INVALID_GEOMETRY: non-finite coordinates")
        multi_type = {'POINT': 'MultiPoint', 'LINE': 'MultiLineString'}.get(kind)
        if g.geom_type == multi_type and multipart == 'reject':
            raise BridgeError(
                'MULTIPART_IMPORT: explicitly select multipart=explode to create separate native records with copied attributes'
            )
        if g.geom_type not in expected_types and not (g.geom_type == multi_type and multipart == 'explode'):
            raise BridgeError(
                f"INVALID_GEOMETRY: feature {feature_ids[idx]} has type {g.geom_type}, expected {expected_types}"
            )


def _match_sidecar(features, physical_ids):
    """Match once by physical slot. A repeated user ID is not an identity."""
    if not isinstance(features, list) or len(features) != len(physical_ids):
        raise BridgeError("SIDECAR_IDENTITIES_DIFFER")
    try:
        by_slot = {item["physical_record_id"]: item for item in features}
        # pop enforces a bijection even when the input contains duplicate slots.
        return [by_slot.pop(rid) for rid in physical_ids]
    except (KeyError, TypeError) as exc:
        raise BridgeError("SIDECAR_IDENTITIES_DIFFER") from exc


def _read_manifest(bridge, template, path, actual_sha, kind, gdf):
    supplied = template.get("sidecar") or template.get("manifest")
    sidecar = Path(supplied) if supplied else path.with_suffix(".manifest.json")
    if not supplied and not sidecar.is_file():
        return None, None, gdf.crs
    resolved_sidecar = sidecar.resolve()
    if not resolved_sidecar.is_file():
        raise BridgeError("SIDECAR_NOT_REGULAR_FILE: sidecar must be a regular file")
    if not resolved_sidecar.is_relative_to(bridge.root.resolve()):
        raise BridgeError("SIDECAR_NOT_PROJECT_LOCAL: sidecar must be within bridge.root")
    try:
        raw = resolved_sidecar.read_bytes()
        manifest_data = json.loads(raw.decode("utf-8"))
    except (ValueError, OSError) as exc:
        raise BridgeError(f"INVALID_SIDECAR: {exc}") from exc
    if not isinstance(manifest_data, dict) or not isinstance(manifest_data.get("file_hashes", {}), dict):
        raise BridgeError("INVALID_SIDECAR: expected manifest object and file hashes")

    file_hashes = manifest_data.get("file_hashes", {})
    if manifest_data.get('native_type') != kind:
        raise BridgeError('SIDECAR_NATIVE_TYPE')
    for fname in file_hashes:
        if Path(fname).name != fname or any(c in fname for c in '/\\:<>"|?*'):
            raise BridgeError(f"SIDECAR_INVALID_FILENAME: invalid referenced filename '{fname}'")
    if file_hashes.get(path.name) != actual_sha:
        raise BridgeError('SIDECAR_HASH_VERIFICATION_FAILED: sidecar must hash this exact input')
    for fname, expected_hash in file_hashes.items():
        ref_file = resolved_sidecar.parent / fname
        if not ref_file.is_file():
            raise BridgeError(f"SIDECAR_HASH_VERIFICATION_FAILED: referenced file '{fname}' not found")
        if file_sha256(ref_file) != expected_hash:
            raise BridgeError(
                f"SIDECAR_HASH_VERIFICATION_FAILED: hash mismatch for referenced file '{fname}'"
            )
    physical_id_col = manifest_data.get("physical_id_column")
    if not physical_id_col or physical_id_col not in gdf.columns:
        raise BridgeError("SIDECAR_IDENTITIES_DIFFER")
    ordered = _match_sidecar(manifest_data.get("features"), gdf[physical_id_col].tolist())
    # A verified local GeoJSON otherwise defaults to WGS84 in GDAL.
    source_crs = None if manifest_data.get("crs") is None else gdf.crs
    return ordered, sha(raw), source_crs


def _transform(gdf, source_crs, crs, reproject):
    reprojected = False
    if (source_crs is None) != (crs is None):
        raise BridgeError('IMPORT_CRS_MISMATCH: cannot infer Earth coordinates from a local or absent CRS')
    if source_crs is not None and not source_crs.equals(crs):
        if not reproject:
            raise BridgeError(
                'IMPORT_CRS_MISMATCH: explicitly choose reproject=True with the intended output CRS'
            )
        from pyproj.transformer import TransformerGroup

        group = TransformerGroup(source_crs, crs, always_xy=True, allow_ballpark=False)
        if not group.best_available or not group.transformers:
            raise BridgeError(
                'IMPORT_TRANSFORM_UNAVAILABLE: required datum grids or non-ballpark operation missing'
            )
        # Use the selected non-ballpark transformer, not GeoPandas' implicit
        # fallback selection. Each original segment's vertices are transformed.
        from shapely import transform

        transformer = group.transformers[0]
        gdf = gdf.set_geometry(
            transform(
                gdf.geometry.to_numpy(),
                lambda x, y: transformer.transform(x, y, errcheck=True),
                interleaved=False,
            )
        )
        gdf = gdf.set_crs(crs, allow_override=True)
        reprojected = True
    return gdf, reprojected


def _feature_data(gdf, ordered, template):
    if ordered is not None:
        for item in ordered:
            yield item, dict(item["original_attributes"])
        return
    names = [key for key in gdf if key not in (gdf.geometry.name, "id")]
    if not names:
        for _ in range(len(gdf)):
            yield template, {}
        return
    columns = [map(safe_scalar, gdf[name]) for name in names]
    for values in zip(*columns, strict=True):
        yield template, dict(zip(names, values, strict=True))


def _feature_rows(gdf, ordered, template, kind):
    for item, attrs in _feature_data(gdf, ordered, template):
        row = {"type": "Feature", "properties": attrs}
        if item.get("style"):
            row["style"] = {
                k: v
                for k, v in item["style"].items()
                if k in PARAMS[kind] and type(v) in (int, float) and math.isfinite(v)
            }
        if ordered is not None and kind == "POINT" and item.get("text") is not None:
            row["text"] = item["text"]
        yield row


def _collection(gdf, feature_ids, ordered, template, kind):
    features_list, feature_parts = [], []
    rows = _feature_rows(gdf, ordered, template, kind)
    for fid, geom, feature_dict in zip(feature_ids, gdf.geometry, rows, strict=True):
        components = list(geom.geoms) if geom.geom_type in ('MultiPoint', 'MultiLineString') else [geom]
        for part_index, part in enumerate(components, 1):
            identity = fid if len(components) == 1 else fid + '-part-' + str(part_index)
            features_list.append(feature_dict | {'id': identity, 'geometry': mapping(part)})
            feature_parts.append(
                {
                    'feature_id': identity,
                    'source_feature_id': fid,
                    'part': part_index,
                    'part_count': len(components),
                }
            )

    features_collection = {
        "type": "FeatureCollection",
        "features": features_list,
    }
    return features_collection, feature_parts


def prepare_import(
    bridge: Bridge,
    file: str,
    expected_sha256: str,
    template: dict,
    request_id: str,
    layer: str | None = None,
    expected_members: dict[str, str] | None = None,
    multipart: str = 'reject',
    reproject: bool = False,
) -> dict:
    """Prepare a frozen native branch from GeoJSON, GPKG or a complete SHP set."""
    path = Path(file).resolve(strict=True)
    if not path.is_file():
        raise BridgeError(f"FILE_NOT_FOUND: '{path}' is not a regular file")
    blob = path.read_bytes()
    actual_sha = sha(blob)
    if actual_sha != expected_sha256:
        raise BridgeError("STALE_SOURCE: input file changed or hash mismatch")
    members = _input_members(path)
    if path.suffix.lower() == '.shp' and expected_members is None:
        raise BridgeError(
            'IMPORT_MEMBERS_REQUIRED: use vector_source_info and pass every returned member hash'
        )
    if expected_members is not None and members != expected_members:
        raise BridgeError('STALE_SOURCE_MEMBERS')
    if multipart not in ('reject', 'explode'):
        raise BridgeError('MULTIPART_IMPORT: reject or explode required')
    if type(reproject) is not bool:
        raise BridgeError('IMPORT_REPROJECT: boolean required')
    kind, crs = _template(template)
    gdf, feature_ids = _read_frame(path, blob, layer)
    _validate_geometry(gdf, feature_ids, kind, multipart)
    ordered, sidecar_sha, source_crs = _read_manifest(bridge, template, path, actual_sha, kind, gdf)
    gdf, reprojected = _transform(gdf, source_crs, crs, reproject)
    features_collection, feature_parts = _collection(gdf, feature_ids, ordered, template, kind)
    if _input_members(path) != members:
        raise BridgeError('STALE_SOURCE_MEMBERS')
    provenance = dict(template.get('provenance', {})) | {
        'operation': 'vector.import',
        'input_file': str(path),
        'input_sha256': actual_sha,
        'input_members': members,
        'multipart': multipart,
        'feature_parts': feature_parts,
        'source_crs_wkt': source_crs.to_wkt() if source_crs is not None else None,
        'output_crs_wkt': crs.to_wkt() if crs is not None else None,
        'reprojected': reprojected,
        'sidecar_sha256': sidecar_sha,
        'backend': 'GeoPandas/Pyogrio',
    }
    return prepare_creation(bridge, features_collection, template | {'provenance': provenance}, request_id)
