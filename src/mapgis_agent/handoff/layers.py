"""Read immutable native layers and resolve a common XY coordinate contract."""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path

import numpy as np
import pandas as pd
import shapely
from pyproj import CRS
from pyproj.exceptions import CRSError

from ..cad.units import map_scale
from ..foundation import BridgeError, file_sha256, json_text, scalar, sha
from ..io.crs_sidecar import explicit_crs, sidecar_path
from ..snapshot import read_snapshot


@dataclass
class _Layer:
    name: str
    source: dict
    kind: str
    crs: CRS | None
    fields: tuple
    data_frame: pd.DataFrame
    geometries: np.ndarray
    ids: tuple[int, ...]
    styles: list[dict]
    texts: list[str | None]
    map_scale: float | None = None

    @cached_property
    def records(self) -> list[dict]:
        """Materialize the legacy row view only for consumers that require it."""
        columns = self.data_frame.columns.tolist()
        rows = self.data_frame.to_numpy().tolist()
        return [
            {
                'id': rid,
                'geometry': geometry,
                'style': style,
                'text': text,
                'properties': dict(zip(columns, map(scalar, values), strict=True)),
            }
            for rid, geometry, style, text, values in zip(
                self.ids, self.geometries, self.styles, self.texts, rows, strict=True
            )
        ]

    def extent(self):
        return _extent(self.geometries)


def _extent(geometries):
    items = np.asarray(geometries if hasattr(geometries, '__len__') else list(geometries), dtype=object)
    if not len(items) or shapely.is_empty(items).any() or not shapely.is_valid(items).all():
        raise BridgeError('INTERCHANGE_GEOMETRY: nonempty valid finite features required')
    bounds = shapely.total_bounds(items).tolist()
    if not all(map(math.isfinite, bounds)):
        raise BridgeError('INTERCHANGE_GEOMETRY: nonempty valid finite features required')
    return {'feature_count': len(items), 'bounds': bounds}


def _fingerprint(path):
    return {'name': path.name, 'sha256': file_sha256(path), 'bytes': path.stat().st_size}


def _json(path, data):
    path.write_text(json_text(data) + '\n', encoding='utf-8')


def _load_json(path):
    return json.loads(path.read_text(encoding='utf-8'))


def _load_layer(root, value, snapshots, *, cad=False):
    spec = {'file': value} if isinstance(value, (str, Path)) else value
    if not isinstance(spec, dict) or 'file' not in spec or set(spec) - {'file', 'expected_sha256', 'layer'}:
        raise BridgeError('INTERCHANGE_SOURCE: bind file, expected_sha256 and optional layer')
    source = (root / spec['file']).resolve(strict=True)
    if source.suffix.lower() not in ('.wt', '.wl', '.wp') or not source.is_file():
        raise BridgeError('INTERCHANGE_SOURCE: expected saved WT/WL/WP')
    name = spec.get('layer') or source.stem
    if (
        not isinstance(name, str)
        or not re.fullmatch(r'[^\W\d]\w{0,62}', name)
        or name.lower().startswith(('sqlite_', 'gpkg_'))
    ):
        raise BridgeError('INTERCHANGE_LAYER: use distinct identifier-style layer names')
    snapshot = read_snapshot(source, expected_sha256=spec.get("expected_sha256"))
    if snapshot.sidecar_bytes is not None:
        sidecar = sidecar_path(source)
        snapshots[sidecar] = {
            "name": sidecar.name,
            "sha256": snapshot.sidecar_sha256,
            "bytes": len(snapshot.sidecar_bytes),
        }
    binding = {"name": source.name, "sha256": snapshot.blob_sha256, "bytes": len(snapshot.blob)}
    if spec.get("expected_sha256", binding["sha256"]) != binding["sha256"]:
        raise BridgeError("STALE_SOURCE: inspect the current native file first")
    snapshots[source] = binding
    ids = snapshot.ids
    data = snapshot.readonly_reader_facade().data.copy(deep=False)
    data.columns = snapshot.attr_columns
    styles = snapshot.batch_styles(range(len(ids)))
    texts = list(map(snapshot.annotation_text, ids)) if snapshot.shape_type == "POINT" else [None] * len(ids)
    # Legacy unreferenced drawings can decode to the empty string.
    try:
        crs = CRS.from_user_input(snapshot.effective_crs) if snapshot.effective_crs else None
    except (CRSError, TypeError, ValueError) as exc:
        raise BridgeError("INTERCHANGE_CRS: invalid source coordinate reference") from exc
    layer = _Layer(
        name,
        binding,
        snapshot.shape_type,
        crs,
        snapshot.fields,
        data,
        snapshot.geom_array,
        ids,
        styles,
        texts,
        map_scale(root, snapshot) if cad else None,
    )
    layer.extent()
    return layer


def _coordinate_contract(layers, supplied, target):
    known = [layer.crs for layer in layers if layer.crs is not None]
    local = isinstance(supplied, dict) and supplied.get('kind') == 'local'
    try:
        declared = (
            explicit_crs(supplied)
            if isinstance(supplied, dict)
            else CRS.from_user_input(supplied)
            if supplied
            else None
        )
    except (CRSError, TypeError, ValueError) as exc:
        raise BridgeError('INTERCHANGE_CRS: use an explicit CRS or referenced local grid') from exc
    if (local and known) or (supplied is None and len(known) != len(layers)):
        raise BridgeError('INTERCHANGE_CRS: bind one explicit frame for all input layers')
    crs = declared or (known[0] if known else None)
    if crs is None:
        if not local or target in ('arcgis_pro', 'qgis_gpkg', 'geosciml_lite'):
            raise BridgeError('INTERCHANGE_CRS: target needs a geographic or projected CRS')
        return {
            'axis_order': 'xy',
            'local': supplied,
            'unit': supplied['unit'],
            'crs_uri': None,
            'wkt2': None,
        }
    if not ((crs.is_projected or crs.is_geographic) and len(crs.axis_info) == 2):
        raise BridgeError('INTERCHANGE_CRS: expected a horizontal 2D CRS')
    if any(not crs.equals(other, ignore_axis_order=True) for other in known):
        raise BridgeError('INTERCHANGE_CRS: input frames differ, including any false easting')
    if target in ('coreldraw', 'surpac') and not crs.is_projected:
        raise BridgeError('INTERCHANGE_CRS: CAD and string files require planar coordinates')
    wkt = crs.to_wkt(version='WKT2_2019')
    authority = crs.to_authority(min_confidence=100)
    uri = (
        f'http://www.opengis.net/def/crs/{authority[0]}/0/{authority[1]}'
        if authority
        else 'urn:mapgis:crs:sha256:' + sha(wkt.encode('utf8'))
    )
    return {'axis_order': 'xy', 'crs_uri': uri, 'wkt2': wkt, 'unit': crs.axis_info[0].unit_name}


def _parts(geometry):
    return geometry.geoms if geometry.geom_type.startswith('Multi') else (geometry,)


def _strings(geometry):
    for part in _parts(geometry):
        if part.geom_type == 'Polygon':
            yield from (ring.coords for ring in (part.exterior, *part.interiors))
        else:
            yield part.coords


def _group_extent(records):
    return _extent(geometry for group in records.values() for geometry in group) | {
        'feature_count': len(records)
    }
