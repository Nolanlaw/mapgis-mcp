"""Surpac STR and drillhole CSV production and structural readback."""

import csv
import math
import re

from shapely.geometry import Point

from ..borehole import validate_intervals
from ..foundation import BridgeError
from .layers import _fingerprint, _group_extent, _strings

DRILL_COLUMNS = {
    'collar': ('hole_id', 'y', 'x', 'z', 'max_depth'),
    'survey': ('hole_id', 'depth', 'dip', 'azimuth'),
    'lithology': ('hole_id', 'depth_from', 'depth_to', 'lithology', 'description'),
}


def _write_str(path, layers, base_z):
    with path.open('w', encoding='ascii', newline='') as stream:
        writer = csv.writer(stream)
        writer.writerow(('mapgis', '', 'axes=Y:Northing X:Easting Z:Elevation', ''))
        writer.writerow((0, 0, 0, 0, 0, 0, 0))
        string_no = 0
        for layer_no, layer in enumerate(layers, 1):
            for record in layer.records:
                string_no += 1
                if string_no > 32000:
                    raise BridgeError('INTERCHANGE_SURPAC: string IDs are limited to 32000')
                description = f'L{layer_no}:R{record["id"]}'
                for coordinates in _strings(record['geometry']):
                    for x, y, *rest in coordinates:
                        writer.writerow((string_no, y, x, rest[0] if rest else base_z, description))
                    writer.writerow((0, 0, 0, 0, ''))
        writer.writerow((0, 0, 0, 0, 'END'))


def _drillholes(root, definitions, snapshots):
    from ..geology_section import _read_tables

    if not isinstance(definitions, dict) or set(definitions) != set(DRILL_COLUMNS):
        raise BridgeError('INTERCHANGE_DRILLHOLES: bind collar, survey and lithology tables')
    tables = {}
    by_path = {}
    for kind, spec in definitions.items():
        if not isinstance(spec, dict) or not {"file", "expected_sha256"} <= set(spec) <= {
            "file",
            "expected_sha256",
            "sheet",
        }:
            raise BridgeError("DRILLHOLE_LEDGER_SOURCE: " + kind)
        path = (root / spec['file']).resolve(strict=True)
        by_path.setdefault(path, []).append((kind, spec))
    for path, bindings in by_path.items():
        snapshots[path] = _fingerprint(path)
        parsed, binding = _read_tables(path, bindings)
        if binding["sha256"] != snapshots[path]["sha256"]:
            raise BridgeError("STALE_SOURCE: drillhole ledger changed")
        tables.update(parsed)
    for rows in tables.values():
        if not rows:
            raise BridgeError('INTERCHANGE_DRILLHOLES: all three tables require actual rows')

    collars = {row['hole_id']: row for row in tables['collar']}
    if len(collars) != len(tables['collar']):
        raise BridgeError('BOREHOLE_DUPLICATE')
    stations = {hole: [] for hole in collars}
    intervals = {hole: [] for hole in collars}
    for key, group in [('survey', stations), ('lithology', intervals)]:
        for row in tables[key]:
            if row['hole_id'] not in group:
                raise BridgeError('BOREHOLE_UNKNOWN')
            group[row['hole_id']].append(row)

    result = {name: [] for name in DRILL_COLUMNS}
    for hole, collar in collars.items():
        survey = stations[hole]
        depths = [row['md'] for row in survey]
        if (
            len(depths) < 2
            or depths[0] != 0
            or any(b <= a for a, b in zip(depths, depths[1:]))
            or any(not (0 <= row['azimuth'] < 360 and 0 <= row['inclination'] < 180) for row in survey)
        ):
            raise BridgeError(
                'INTERCHANGE_DRILLHOLES: ordered survey from MD zero and valid azimuth/inclination required'
            )
        logged, _ = validate_intervals(
            [{key: value for key, value in row.items() if key != 'hole_id'} for row in intervals[hole]],
            depths[-1],
        )
        result['collar'].append(
            (hole, collar['northing'], collar['easting'], collar['elevation'], depths[-1])
        )
        result['survey'].extend((hole, row['md'], row['inclination'] - 90, row['azimuth']) for row in survey)
        result['lithology'].extend(
            (hole, row['top'], row['base'], row['unit'], row['description']) for row in logged
        )
    return result


def _write_surpac(folder, root, layers, contract, metadata, snapshots):
    if contract['unit'] not in ('metre', 'meter'):
        raise BridgeError('INTERCHANGE_CRS: Surpac drilling handoff requires XY in metres')
    base_z = metadata.get('default_z')
    if any(not record['geometry'].has_z for layer in layers for record in layer.records):
        if type(base_z) not in (int, float) or not math.isfinite(base_z):
            raise BridgeError('INTERCHANGE_SURPAC: declare default_z for 2D vector features')
    tables = _drillholes(root, metadata.get('drillholes'), snapshots)
    _write_str(folder / 'mapgis.str', layers, base_z)
    for name, rows in tables.items():
        with (folder / f'{name}.csv').open('w', encoding='utf-8-sig', newline='') as stream:
            writer = csv.writer(stream)
            writer.writerow(DRILL_COLUMNS[name])
            writer.writerows(rows)
    return {name: len(rows) for name, rows in tables.items()}


def _read_str(path, layers):
    with path.open(encoding='ascii', newline='') as stream:
        records = list(csv.reader(stream))
    if (
        len(records) < 5
        or len(records[0]) != 4
        or list(map(float, records[1])) != [0.0] * 7
        or records[-1] != ['0', '0', '0', '0', 'END']
    ):
        raise BridgeError('INTERCHANGE_READBACK: invalid STR header, axis or END')
    groups = {item['name']: {} for item in layers}
    bindings = {}
    for number, north, east, z, description in records[2:-1]:
        identity = int(number)
        north, east, z = float(north), float(east), float(z)
        if identity == 0 and (north, east, z, description) == (0.0, 0.0, 0.0, ''):
            continue
        if not (0 < identity <= 32000 and all(map(math.isfinite, (north, east, z)))):
            raise BridgeError('INTERCHANGE_READBACK: invalid STR coordinate row')
        match = re.fullmatch(r'L([1-9]\d*):R([1-9]\d*)', description)
        if not match or int(match[1]) > len(layers):
            raise BridgeError('INTERCHANGE_READBACK: invalid STR physical record reference')
        name = layers[int(match[1]) - 1]['name']
        key = (name, int(match[2]))
        if bindings.setdefault(identity, key) != key:
            raise BridgeError('INTERCHANGE_READBACK: ambiguous STR identity')
        groups[name].setdefault(identity, []).append(Point(east, north))
    return {name: _group_extent(items) for name, items in groups.items()}


def _read_surpac(folder, manifest):
    for name, fields in DRILL_COLUMNS.items():
        with (folder / f'{name}.csv').open(encoding='utf-8-sig', newline='') as stream:
            table = csv.DictReader(stream)
            if table.fieldnames != list(fields):
                raise BridgeError('INTERCHANGE_READBACK: invalid drillhole CSV schema')
            rows = list(table)
        if len(rows) != manifest['drillhole_counts'][name] or not rows:
            raise BridgeError('INTERCHANGE_READBACK: drillhole CSV row count differs')
        for row in rows:
            if set(row) != set(fields) or any(value is None for value in row.values()) or not row['hole_id']:
                raise BridgeError('INTERCHANGE_READBACK: invalid drillhole CSV row')
            numbers = set(fields) - {'hole_id', 'lithology', 'description'}
            if not all(math.isfinite(float(row[col])) for col in numbers):
                raise BridgeError('INTERCHANGE_READBACK: non-finite drillhole value')
    return _read_str(folder / 'mapgis.str', manifest['layers'])
