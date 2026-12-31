"""OGR source inventory and companion file identities."""

from pathlib import Path

import pyogrio

from ..foundation import BridgeError, file_sha256


def _input_members(path: Path) -> dict[str, str]:
    """Freeze OGR's known shapefile companions, including encoding and CRS."""
    if path.suffix.lower() not in ('.json', '.geojson', '.gpkg', '.shp'):
        raise BridgeError('UNSUPPORTED_IMPORT_FORMAT: GeoJSON, GPKG or SHP required')
    paths = [path]
    if path.suffix.lower() == '.shp':
        suffixes = {
            '.shp',
            '.shx',
            '.dbf',
            '.prj',
            '.cpg',
            '.qix',
            '.sbn',
            '.sbx',
            '.qpj',
            '.idm',
            '.ind',
            '.shp.xml',
            '.dbf.xml',
            '.shp.aux.xml',
        }
        prefix = path.stem.casefold()
        paths = []
        for candidate in path.parent.iterdir():
            tail = candidate.name.casefold()[len(prefix) :]
            if not candidate.name.casefold().startswith(prefix + '.') or (
                tail not in suffixes and not tail.endswith('.atx')
            ):
                continue
            paths.append(candidate)
        names = {p.name.casefold() for p in paths}
        if not {prefix + s for s in ('.shp', '.shx', '.dbf')} <= names:
            raise BridgeError(
                'IMPORT_MEMBERS_REQUIRED: shapefile needs .shp, .shx and .dbf; input files are not repaired in place'
            )
    members = {}
    for member in sorted(paths, key=lambda p: p.name.casefold()):
        if member.is_symlink() or not member.is_file() or member.resolve().parent != path.parent:
            raise BridgeError('IMPORT_MEMBER_TYPE')
        members[member.name] = file_sha256(member)
    return members


def vector_source_info(file: str, layer: str | None = None) -> dict:
    """Read actual OGR layers/schema and fingerprint all required local files."""
    path = Path(file).resolve(strict=True)
    if not path.is_file():
        raise BridgeError('FILE_NOT_FOUND')
    members = _input_members(path)
    layers = pyogrio.list_layers(path)
    if len(layers) > 1000:
        raise BridgeError('TOO_MANY_LAYERS')
    names = [str(row[0]) for row in layers]
    if layer is not None and layer not in names:
        raise BridgeError('LAYER_NOT_FOUND')
    result = []
    for name in names:
        if layer is not None and layer != name:
            continue
        info = pyogrio.read_info(path, layer=name)
        result.append(
            {
                'name': name,
                'driver': info['driver'],
                'geometry_type': info['geometry_type'],
                'feature_count': int(info['features']),
                'crs': info['crs'],
                'encoding': info['encoding'],
                'fields': [{'name': str(n), 'dtype': str(t)} for n, t in zip(info['fields'], info['dtypes'])],
                'bounds': None if info['total_bounds'] is None else [float(v) for v in info['total_bounds']],
            }
        )
    if _input_members(path) != members:
        raise BridgeError('STALE_SOURCE_MEMBERS')
    return {
        'file': str(path),
        'sha256': members[path.name],
        'members': members,
        'layers': result,
        'backend': 'GeoPandas/Pyogrio/GDAL',
        'input_modified': False,
    }
