"""Export a content-verified snapshot, then reopen and compare every column."""

from __future__ import annotations

import json
import math
from itertools import repeat
from pathlib import Path

import geopandas as gpd
import numpy as np
import shapely
from pyproj import CRS

from ..foundation import (
    BridgeError,
    atomic_write_json,
    file_sha256,
    json_text,
    safe_scalar,
)
from ..ledger.sqlite_ledger import SQLiteLedger as Bridge
from ..snapshot import read_snapshot
from .companions import companion_guard


def _driver(driver):
    key = driver.strip().lower()
    if key in ("geojson", "json"):
        return "GeoJSON", ".geojson"
    if key in ("gpkg", "geopackage"):
        return "GPKG", ".gpkg"
    if key in ("esri shapefile", "shapefile", "shp"):
        return "ESRI Shapefile", ".shp"
    raise BridgeError(f"UNSUPPORTED_DRIVER: driver '{driver}' is not supported")


def _safe_dbf_field_name(name: str) -> str:
    """Truncate field name to fit DBF 10-byte limit without breaking UTF-8 characters."""
    encoded = str(name).encode("utf-8")
    if len(encoded) <= 10:
        return str(name)
    return encoded[:10].decode("utf-8", errors="ignore")


def _dbf_fields(data):
    names = {name: _safe_dbf_field_name(name) for name in data}
    if len({name.casefold() for name in names.values()}) != len(names):
        raise BridgeError("SHAPEFILE_FIELD_COLLISION: field name truncation collision in Shapefile export")
    for col, values in data.items():
        for val in values:
            if isinstance(val, str) and len(val.encode("utf-8")) > 254:
                raise BridgeError(f"SHAPEFILE_STRING_TRUNCATION: string in field '{col}' exceeds 254 bytes")
            if isinstance(val, int) and abs(val) >= 10**18:
                raise BridgeError(f"SHAPEFILE_NUMERIC_TRUNCATION: integer in field '{col}' exceeds 18 digits")
    return names


def _attributes_equal(expected, observed):
    left, right = expected.to_numpy(copy=False), observed.to_numpy(copy=False)
    # Compare integral columns without promotion to double. For floating
    # columns use the same symmetric tolerance as math.isclose, including nulls.
    if left.dtype.kind in "iub" and left.dtype == right.dtype:
        return np.array_equal(left, right)
    if left.dtype.kind == "f" and right.dtype.kind in "iuf":
        a, b = left.astype("float64", copy=False), right.astype("float64", copy=False)
        finite = np.isfinite(a)
        if not np.array_equal(finite, np.isfinite(b)):
            return False
        if not finite.all():
            a, b = a[finite], b[finite]
        tolerance = 1e-12 * np.maximum(1.0, np.maximum(np.abs(a), np.abs(b)))
        return bool((np.abs(a - b) <= tolerance).all())
    if expected.equals(observed):
        return True
    for a, b in zip(map(safe_scalar, expected), map(safe_scalar, observed), strict=True):
        if a == b or (
            isinstance(a, float)
            and isinstance(b, (float, int))
            and math.isclose(a, b, rel_tol=1e-12, abs_tol=1e-12)
        ):
            continue
        return False
    return True


def _verify_export(path, frame, fields):
    other = gpd.read_file(path)
    if len(other) != len(frame):
        raise BridgeError(
            f"READBACK_VERIFICATION_FAILED: expected {len(frame)} features, read back {len(other)}"
        )
    a, b = frame.geometry.to_numpy(), other.geometry.to_numpy()
    # Ring winding and single-to-multi promotion can change without moving XY.
    changed = np.flatnonzero(~shapely.equals_exact(a, b, tolerance=1e-6))
    if len(changed):
        distances = shapely.hausdorff_distance(a[changed], b[changed])
        bad = changed[~np.isfinite(distances) | (distances >= 1e-6)]
        if len(bad):
            raise BridgeError(f"READBACK_VERIFICATION_FAILED: geometry mismatch at index {bad[0]}")
    for name in fields:
        if name not in other.columns:
            raise BridgeError(f"READBACK_VERIFICATION_FAILED: attribute column '{name}' missing in readback")
        if not _attributes_equal(frame[name], other[name]):
            raise BridgeError(f"READBACK_ATTRIBUTE_LOSS: {name}")
    if frame.crs is not None:
        if other.crs is None or not frame.crs.equals(other.crs, ignore_axis_order=True):
            raise BridgeError("READBACK_CRS_LOSS")
        if path.suffix == ".shp" and not path.with_suffix(".prj").is_file():
            raise BridgeError("READBACK_CRS_LOSS: missing .prj")


def _styles(snapshot, reader):
    # Manifest v1 includes *all* finite graphic fields, even those hidden
    # by the feature editor for a particular point subtype.
    params = getattr(reader, snapshot.shape_type.lower() + "_params")
    if params is None or params.empty:
        return repeat({}, len(snapshot.ids))
    values = params.to_numpy(copy=False)
    if values.dtype.kind in "iuf" and np.all((values == values[0]) | np.isnan(values)):
        # A single symbol often covers an entire survey. A shared dictionary
        # suffices here because the only consumer is the JSON encoder.
        style = {
            str(k): v for k, v in zip(params.columns, values[0].tolist(), strict=True) if math.isfinite(v)
        }
        return repeat(style, len(snapshot.ids))
    columns = snapshot._style_columns
    return (
        {k: v for k, v in zip(columns, row, strict=True) if type(v) in (int, float)}
        for row in zip(*columns.values(), strict=True)
    )


def _features(snapshot, reader):
    attrs = snapshot.batch_attributes(range(len(snapshot.ids)), safe=True)
    texts = (
        map(snapshot.annotation_text, snapshot.ids)
        if snapshot.shape_type == "POINT"
        else repeat(None, len(snapshot.ids))
    )
    return [
        {
            "physical_record_id": rid,
            "attribute_ID": row.get("ID"),
            "style": style,
            "text": text,
            "original_attributes": row,
        }
        for rid, row, style, text in zip(snapshot.ids, attrs, _styles(snapshot, reader), texts, strict=True)
    ]


def export_vector(file: str, expected_sha256: str, output_directory: str, driver: str = "GeoJSON") -> dict:
    """Write a new vector dataset and its hash-bound native manifest."""
    snapshot = read_snapshot(file, expected_sha256=expected_sha256)
    if snapshot.blob_sha256 != expected_sha256:
        raise BridgeError("STALE_SOURCE: inspect the current native file first")
    return _export_snapshot(snapshot, Path(output_directory).resolve(), driver)


def _export_snapshot(snapshot, out_dir, driver):
    if out_dir.exists():
        raise BridgeError(
            f"DESTINATION_EXISTS: output_directory '{out_dir}' already exists; export requires newly created empty directory"
        )
    driver_name, ext = _driver(driver)
    path, ids = snapshot.path, snapshot.ids
    actual_sha, shape_type = snapshot.blob_sha256, snapshot.shape_type
    reader = snapshot.readonly_reader_facade()
    crs = CRS.from_user_input(snapshot.effective_crs) if snapshot.effective_crs else None
    data = reader.data
    names = {col.casefold() for col in snapshot.attr_columns}
    rec_col = "mgis_rec"
    while rec_col.casefold() in names:
        rec_col = "_" + rec_col

    columns = data.copy(deep=False)
    columns[rec_col] = np.asarray(ids, dtype=np.int64)
    field_map = _dbf_fields(columns) if ext == ".shp" else {key: key for key in columns}
    columns.columns = list(field_map.values())
    frame = gpd.GeoDataFrame(columns, geometry=snapshot.geom_array, crs=crs, copy=False)
    out_dir.mkdir(parents=True, exist_ok=False)
    stem = path.stem
    out_file = out_dir / f"{stem}{ext}"
    frame.to_file(out_file, driver=driver_name, index=False)
    if ext == ".shp" and crs is not None and crs.is_projected and crs.axis_info[0].direction == "north":
        # GDAL's default ESRI WKT omits AXIS. A standalone .prj reader
        # would infer east/north for the north/east CGCS2000 zone definitions.
        prj = crs.to_wkt(version="WKT1_ESRI", output_axis_rule=True)
        out_file.with_suffix(".prj").write_text(prj, encoding="utf-8")
    if driver_name == "GeoJSON" and crs is not None:
        # GeoJSON 2008 explicitly names the source CRS, including custom WKT.
        document = json.loads(out_file.read_bytes())
        document["crs"] = {"type": "name", "properties": {"name": crs.to_wkt()}}
        out_file.write_text(json_text(document), encoding="utf8")
    _verify_export(out_file, frame, field_map.values())
    file_hashes = {f.name: file_sha256(f) for f in sorted(out_dir.iterdir()) if f.is_file()}

    manifest = {
        "source_file": str(path),
        "source_sha256": actual_sha,
        "driver": driver_name,
        "format_variant": "GeoJSON 2008 named CRS" if driver_name == 'GeoJSON' else driver_name,
        "native_type": shape_type,
        "crs": crs.to_wkt() if crs else None,
        "physical_id_column": rec_col,
        "field_schema": {col: str(dtype) for col, dtype in data.dtypes.items()},
        "field_map": field_map,
        "file_hashes": file_hashes,
        "features": _features(snapshot, reader),
    }
    manifest_file = out_dir / f"{stem}.manifest.json"
    atomic_write_json(manifest_file, manifest)

    return {
        "status": "SUCCESS",
        "driver": driver_name,
        "output_directory": str(out_dir),
        "exported_file": str(out_file),
        "manifest_file": str(manifest_file),
        "source_sha256": actual_sha,
        "feature_count": len(ids),
        "file_hashes": file_hashes,
    }


def prepare_export(bridge: Bridge, file: str, expected_sha256: str, driver: str, request_id: str) -> dict:
    from ..artifacts import begin_bundle, fail_bundle, finish_bundle

    path = Path(file).resolve(strict=True)
    _, extension = _driver(driver)
    payload = {
        "operation": "vector.export",
        "source": str(path),
        "expected_sha256": expected_sha256,
        "driver": driver,
    }
    snapshot = read_snapshot(path, expected_sha256=expected_sha256)
    companion = companion_guard(snapshot)
    stage, receipt, new = begin_bundle(
        bridge,
        payload,
        request_id,
        [{"file": str(path), "sha256": expected_sha256}, companion],
        path.stem + extension,
    )
    if not new:
        return receipt
    try:
        result = _export_snapshot(snapshot, stage / "files", driver)
        return finish_bundle(
            bridge,
            request_id,
            stage / "files",
            {
                "backend": "GeoPandas/Pyogrio",
                "driver": result["driver"],
                "feature_count": result["feature_count"],
                "source_preserved": True,
            },
        )
    except Exception as exc:
        fail_bundle(bridge, request_id, exc)
        raise
