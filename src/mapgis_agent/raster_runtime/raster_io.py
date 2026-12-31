"""Read, fingerprint and snapshot a complete raster with its sibling files."""
from __future__ import annotations

import hashlib
import math
from pathlib import Path
import shutil

import numpy as np
import rasterio
from rasterio.windows import Window

from ..foundation import BridgeError, file_sha


def raster_info(path:Path)->dict:
    with rasterio.open(path) as raster:
        digest=hashlib.sha256();mask_digest=hashlib.sha256();valid_pixels=[];opaque_pixels=[]
        for band in range(1,raster.count+1):
            valid=0;opaque=0
            for row in range(0,raster.height,128):
                # Fixed scanline order makes the hash independent of TIFF tile/compression layout.
                digest.update(raster.read(band,window=Window(0,row,raster.width,min(128,raster.height-row))).tobytes())
                mask=raster.read_masks(band,window=Window(0,row,raster.width,min(128,raster.height-row)))
                mask_digest.update(mask.tobytes());valid+=int(np.count_nonzero(mask));opaque+=int(np.count_nonzero(mask==255))
            valid_pixels.append(valid);opaque_pixels.append(opaque)
        gcps,gcp_crs=raster.gcps
        return {'width':raster.width,'height':raster.height,'bands':raster.count,'dtypes':list(raster.dtypes),
            'pixel_sha256':digest.hexdigest(),'crs_wkt':raster.crs.to_wkt() if raster.crs else None,
            'transform':list(raster.transform)[:6],'gcp_crs_wkt':gcp_crs.to_wkt() if gcp_crs else None,
            'gcps':[{'pixel':[p.col,p.row],'world':[p.x,p.y]} for p in gcps],
            'nodata':raster.nodata,'color_interpretation':[v.name for v in raster.colorinterp],
            'mask_sha256':mask_digest.hexdigest(),'valid_pixels_by_band':valid_pixels,'opaque_pixels_by_band':opaque_pixels}


def _pixels_equal(a,b):
    keys=['width','height','bands','dtypes','pixel_sha256']
    keys+=[k for k in ('nodata','mask_sha256') if k in a]
    return all(a[k]==b[k] for k in keys)


def _native_mask_profile(source,info):
    nodata=info['nodata']
    if nodata is None:
        if any(n!=info['width']*info['height'] for n in info['opaque_pixels_by_band']):
            raise BridgeError('NATIVE_RASTER_MASK: explicitly flatten or convert masked pixels before native import; transparency must not silently disappear')
        return
    if not math.isfinite(nodata):raise BridgeError('NATIVE_RASTER_FINITE_NODATA_REQUIRED')
    with rasterio.open(source) as raster:
        for row in range(0,raster.height,256):
            for col in range(0,raster.width,256):
                window=Window(col,row,min(256,raster.width-col),min(256,raster.height-row))
                for band in range(1,raster.count+1):
                    values=raster.read(band,window=window)
                    expected=(values!=nodata).astype('uint8')*255
                    if not np.array_equal(expected,raster.read_masks(band,window=window)):
                        raise BridgeError('NATIVE_RASTER_MASK: an additional mask/alpha cannot be represented by the single native numeric nodata marker')


def _raster_members(source):
    with rasterio.open(source) as raster:paths={Path(p).resolve(strict=True) for p in raster.files}
    paths.add(source)
    candidates=[source.with_name(source.name+suffix) for suffix in ('.aux.xml','.msk','.ovr')]
    candidates+=[source.with_suffix(suffix) for suffix in ('.tfw','.tifw','.wld','.prj','.aux','.rrd')]
    paths.update(p.resolve(strict=True) for p in candidates if p.is_file())
    if any(p.parent!=source.parent for p in paths):raise BridgeError('RASTER_SIBLING_DEPENDENCIES_REQUIRED: materialize external VRT/network sources first')
    return {p.name:file_sha(p) for p in sorted(paths)}


def raster_source_info(file:str,expected_sha256:str|None=None)->dict:
    source=Path(file).resolve(strict=True)
    members=_raster_members(source)
    if expected_sha256 is not None and members[source.name]!=expected_sha256:raise BridgeError('STALE_SOURCE')
    info=raster_info(source)
    if _raster_members(source)!=members:raise BridgeError('STALE_DURING_RASTER_READ')
    return {'file':str(source),'source_sha256':members[source.name],'members':members,'raster':info,
            'dependency_policy':'All GDAL-reported sibling files plus recognized mask/georeference/index sidecars; external VRT/network dependencies must first be materialized'}


def _raster_sources(source,expected_sha256,expected_members):
    members=_raster_members(source)
    if members[source.name]!=expected_sha256:raise BridgeError('STALE_SOURCE')
    if len(members)>1 and expected_members is None:raise BridgeError('RASTER_MEMBER_HASHES_REQUIRED: inspect raster_source_info and pass its complete members map')
    if expected_members is not None and expected_members!=members:raise BridgeError('STALE_RASTER_MEMBER')
    return [{'file':str(source.parent/name),'sha256':digest} for name,digest in members.items()]


def _snapshot_raster(source,sources,folder):
    folder.mkdir()
    for member in sources:
        path=Path(member['file']);copy=folder/path.name;shutil.copyfile(path,copy)
        if file_sha(copy)!=member['sha256']:raise BridgeError('STALE_RASTER_MEMBER')
    snapshot=folder/source.name
    if set(_raster_members(snapshot))!={Path(s['file']).name for s in sources}:
        raise BridgeError('RASTER_SNAPSHOT_DEPENDENCY_MISMATCH')
    return snapshot
