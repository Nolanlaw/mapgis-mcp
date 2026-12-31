"""GeoSciML-Lite feature mapping and readback."""

from shapely.geometry import mapping, shape

from ..foundation import BridgeError
from .layers import _extent, _json, _load_json


def _first_code(properties, keys):
    return next((str(properties[key]) for key in keys if properties.get(key) not in (None, '')), None)


def _write_geosciml(folder, layers, contract, metadata):
    stratigraphy = ('stratigraphic_code', 'SF_CODE', 'CODE', '地层代号')
    lithology = ('lithology_code', 'LITH_CODE', '岩性代码', '岩性')
    if metadata.get('stratigraphy_field'):
        stratigraphy = (metadata['stratigraphy_field'],)
    if metadata.get('lithology_field'):
        lithology = (metadata['lithology_field'],)
    for layer in layers:
        features = []
        for record in layer.records:
            identifier = f'{layer.name}:{record["id"]}'
            properties = record['properties']
            features.append(
                {
                    'type': 'Feature',
                    'id': identifier,
                    'geometry': mapping(record['geometry']),
                    'properties': {
                        'identifier': identifier,
                        'stratigraphicCode': _first_code(properties, stratigraphy),
                        'lithologyCode': _first_code(properties, lithology),
                        'nativeAttributes': properties,
                        'source': {'sha256': layer.source['sha256'], 'physical_record_id': record['id']},
                    },
                }
            )
        _json(
            folder / f'{layer.name}.geojson',
            {
                'type': 'FeatureCollection',
                'features': features,
                'crs_uri': contract['crs_uri'],
                'crs': {'type': 'name', 'properties': {'name': contract['crs_uri']}},
                'profile': 'GeoSciML-Lite property mapping in GeoJSON with explicit source CRS',
                'bbox': layer.extent()['bounds'],
            },
        )


def _read_geosciml(folder, layers, contract):
    result = {}
    for layer in layers:
        name = layer['name']
        document = _load_json(folder / f'{name}.geojson')
        if document['type'] != 'FeatureCollection' or document['crs_uri'] != contract['crs_uri']:
            raise BridgeError('INTERCHANGE_READBACK: wrong GeoSciML-Lite collection or CRS')
        for feature in document['features']:
            properties = feature['properties']
            if not {'stratigraphicCode', 'lithologyCode', 'source'} <= properties.keys():
                raise BridgeError('INTERCHANGE_READBACK: incomplete GeoSciML-Lite properties')
            if properties['source']['sha256'] != layer['source']['sha256']:
                raise BridgeError('INTERCHANGE_READBACK: GeoSciML-Lite source hash differs')
        result[name] = _extent(shape(feature['geometry']) for feature in document['features'])
    return result
