"""Shared source identity and pixel verification for DEM and TIN renderers."""
from pathlib import Path
import uuid

import numpy as np
import rasterio

from ..foundation import BridgeError, file_sha, sha
from ..native_backend import backend_configuration
from ..raster_runtime.raster_io import _raster_sources
from ..raster_tiles import read_native_tiles


def _bind(sources, additional):
    known = {item['file']: item['sha256'] for item in sources}
    for item in additional:
        path, digest = item['file'], item['sha256']
        if path not in known:
            sources.append(item)
            known[path] = digest
        elif known[path] != digest:
            raise BridgeError('STALE_SOURCE')


def bind_texture(sources, image):
    if image is None:
        return None, []
    path = Path(image.file).resolve(strict=True)
    members = _raster_sources(path, image.expected_sha256, image.expected_members)
    _bind(sources, members)
    return image.model_copy(update={'file': str(path)}), members


def bind_overlay(sources, layer):
    if layer is None:
        return None
    path = Path(layer.file).resolve(strict=True)
    if file_sha(path) != layer.expected_sha256:
        raise BridgeError('STALE_SOURCE')
    _bind(sources, [{'file': str(path), 'sha256': layer.expected_sha256}])
    return layer.model_copy(update={'file': str(path)})


def scene_members(native, events, source_member, code):
    members = {}
    for value in events:
        if value.get('event') != 'scene_file':
            continue
        name = value['name']
        path = source_member(native, name)
        if name in members or file_sha(path) != value['sha256']:
            raise BridgeError(code + '_CANDIDATE_CHANGED')
        members[name] = value['sha256']
    return members


def read_scene_frame(root, stage, files, options, native_image, code, flight_plan=None):
    """Reopen the MSI independently and compare every RGB pixel to the original frame."""
    native = stage / 'native'
    executable, bas = backend_configuration(root)
    read = stage / ('image-read-' + uuid.uuid4().hex[:10])
    read.mkdir()
    raw = read / 'scene.tiles'
    host, _ = native_image(executable, bas, read / 'native', 'to_raw', files / 'scene.msi', raw)
    profile = {'transform': [1., 0., 0., 0., 1., 0.], 'color_interpretation': ['red', 'green', 'blue']}
    read_native_tiles(raw, files / 'scene.tif', profile)
    read_native_tiles(native / 'scene.tiles', read / 'original-frame.tif', profile)
    with rasterio.open(files / 'scene.tif') as ds:
        if ((ds.width, ds.height, ds.count, ds.dtypes) != (options.width, options.height, 3, ('uint8',) * 3)
                or ds.crs or not np.all(ds.read_masks() == 255)):
            raise BridgeError(code + '_PIXEL_PROFILE')
        pixels = ds.read()
    with rasterio.open(read / 'original-frame.tif') as ds:
        if not np.array_equal(ds.read(), pixels):
            raise BridgeError('SCENE_NATIVE_ENCODER_PIXEL_MISMATCH' if code == 'SCENE'
                              else 'TIN_SCENE_ENCODER_PIXEL_MISMATCH')
    if flight_plan and sha(np.moveaxis(pixels,0,2).tobytes())!=flight_plan['frame_details'][-1]['rgb_sha256']:raise BridgeError('TIN_FLIGHT_POSTER_PIXELS')
    with rasterio.open(files / 'scene.png', 'w', driver='PNG', width=options.width, height=options.height,
                       count=3, dtype='uint8') as out:
        out.write(pixels)
    return host, pixels
