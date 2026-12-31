"""ArcGIS Pro and QGIS GeoPackage writing and batched verification."""

import importlib.util
from inspect import signature

import geopandas as gpd
import pyogrio
from pyproj import CRS

from ..foundation import BridgeError, scalar
from .layers import _extent, _json, _load_json
from .qml import _check_qml, _map_native_color, _qml

_HAS_PYARROW = importlib.util.find_spec('pyarrow') is not None
_ARROW_WRITER = 'use_arrow' in signature(pyogrio.write_dataframe).parameters and pyogrio.__gdal_version__ >= (
    3,
    8,
    0,
)
_READ_BATCH_SIZE = 20_000


def _gpkg_frame(layer, crs):
    names = {}
    used = {'fid', 'geometry', 'geom', '_mapgis_record', '_mapgis_label'}
    for name in layer.data_frame.columns:
        column = name
        while column.casefold() in used:
            column = '_' + column
        names[name] = column
        used.add(column.casefold())
    data = layer.data_frame.copy(deep=False)
    data.columns = list(names.values())
    # Preserve the former scalar representation for native date/time fields.
    for name, kind, _ in layer.fields:
        if kind in ('date', 'time') and name in names:
            data[names[name]] = data[names[name]].map(scalar)
        elif kind == 'boolean' and name in names:
            data[names[name]] = data[names[name]].astype('boolean')
    data['_mapgis_record'] = layer.ids
    data['_mapgis_label'] = layer.texts
    return gpd.GeoDataFrame(data, crs=crs, geometry=layer.geometries, copy=False), names


def _write_gpkg_layer(frame, path, layer_name, *, batch_size=50_000):
    if type(batch_size) is not int or batch_size < 1:
        raise ValueError('batch_size must be a positive integer')
    options = {'layer': layer_name, 'driver': 'GPKG'}
    if _ARROW_WRITER:
        options['use_arrow'] = _HAS_PYARROW
    if len(frame) <= batch_size:
        pyogrio.write_dataframe(frame, path, **options)
        return
    # The first batch defines the GPKG schema. Apply the same single/multi
    # promotion as a whole-layer write even if the first multipart comes later.
    types = set(frame.geom_type.unique())
    if any({kind, 'Multi' + kind} == types for kind in ('Polygon', 'LineString', 'Point')):
        options['promote_to_multi'] = True
    for start in range(0, len(frame), batch_size):
        batch = frame[start : start + batch_size]
        pyogrio.write_dataframe(batch, path, append=start > 0, **options)


def _write_gpkg(folder, layers, contract, styles, qgis, *, palette_rules=None):
    fields = {}
    crs = CRS.from_wkt(contract['wkt2'])
    for layer in layers:
        frame, names = _gpkg_frame(layer, crs)
        if qgis:
            _map_native_color(frame, names, styles[layer.name])
            _qml(
                folder / f"{layer.name}.qml",
                layer.kind,
                styles[layer.name],
                frame,
                names,
                palette_rules["entries"],
            )
        _write_gpkg_layer(frame, folder / 'layers.gpkg', layer.name)
        fields[layer.name] = {
            'native_fields': layer.fields,
            'field_map': names,
            'record_field': '_mapgis_record',
            'annotation_field': '_mapgis_label',
        }
    _json(folder / "field-dictionary.json", fields)


def _gpkg_extent(path, name, count):
    if count <= _READ_BATCH_SIZE:
        frame = pyogrio.read_dataframe(path, layer=name)
        if len(frame) != count:
            raise BridgeError('INTERCHANGE_READBACK: GeoPackage feature count differs')
        return _extent(frame.geometry)

    bounds = None
    for offset in range(0, count, _READ_BATCH_SIZE):
        size = min(count - offset, _READ_BATCH_SIZE)
        frame = pyogrio.read_dataframe(path, layer=name, columns=[], skip_features=offset, max_features=size)
        if len(frame) != size:
            raise BridgeError('INTERCHANGE_READBACK: GeoPackage feature count differs')
        x0, y0, x1, y1 = _extent(frame.geometry)['bounds']
        if bounds is None:
            bounds = [x0, y0, x1, y1]
        else:
            bounds = [min(bounds[0], x0), min(bounds[1], y0), max(bounds[2], x1), max(bounds[3], y1)]
    return {'feature_count': count, 'bounds': bounds}


def _read_gpkg(folder, names, contract, qgis, *, expected_counts=None):
    path = folder / 'layers.gpkg'
    if {layer for layer, _ in pyogrio.list_layers(path)} != set(names):
        raise BridgeError('INTERCHANGE_READBACK: unexpected GeoPackage layer names')
    fields = _load_json(folder / 'field-dictionary.json')
    if fields.keys() != set(names):
        raise BridgeError('INTERCHANGE_READBACK: incomplete field dictionary')
    result = {}
    crs = CRS.from_wkt(contract['wkt2'])
    for name in names:
        info = pyogrio.read_info(path, layer=name)
        if not info['crs'] or not CRS.from_user_input(info['crs']).equals(crs, ignore_axis_order=True):
            raise BridgeError('INTERCHANGE_READBACK: GeoPackage CRS changed')
        columns = set(info['fields'])
        if {*fields[name]['field_map'].values(), '_mapgis_record', '_mapgis_label'} != columns:
            raise BridgeError('INTERCHANGE_READBACK: GeoPackage fields differ')
        count = info['features']
        if count < 1 or (expected_counts is not None and count != expected_counts[name]):
            raise BridgeError('INTERCHANGE_READBACK: GeoPackage feature count differs')
        if qgis:
            _check_qml(folder / f'{name}.qml', columns)
        result[name] = _gpkg_extent(path, name, count)
    return result
