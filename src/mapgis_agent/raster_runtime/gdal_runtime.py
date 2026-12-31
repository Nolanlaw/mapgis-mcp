"""One GDAL binding and serialization lock for DEM, visibility and GCP calls."""
import ctypes as C
from functools import lru_cache
import os
from pathlib import Path
import threading

import rasterio

from ..foundation import BridgeError, file_sha


_LOCK = threading.Lock()


@lru_cache(maxsize=1)
def _gdal():
    if os.name!='nt':raise BridgeError('DEM_RUNTIME_PROFILE: use the supplied Windows Rasterio/GDAL runtime')
    folder=Path(rasterio.__file__).resolve().parent.parent/'rasterio.libs'
    candidates=list(folder.glob('gdal-*.dll'))
    if len(candidates)!=1:raise BridgeError('DEM_RUNTIME_PROFILE: one bundled Rasterio GDAL DLL is required')
    path=candidates[0]
    with os.add_dll_directory(str(folder)):library=C.CDLL(str(path))
    signatures=[('GDALAllRegister',None,[]),('GDALVersionInfo',C.c_char_p,[C.c_char_p]),
        ('GDALOpenEx',C.c_void_p,[C.c_char_p,C.c_uint,C.c_void_p,C.c_void_p,C.c_void_p]),
        ('GDALDEMProcessingOptionsNew',C.c_void_p,[C.POINTER(C.c_char_p),C.c_void_p]),
        ('GDALDEMProcessingOptionsFree',None,[C.c_void_p]),
        ('GDALDEMProcessing',C.c_void_p,[C.c_char_p,C.c_void_p,C.c_char_p,C.c_char_p,C.c_void_p,C.POINTER(C.c_int)]),
        ('GDALClose',C.c_int,[C.c_void_p]),('CPLGetLastErrorMsg',C.c_char_p,[])]
    for name,result,args in signatures:
        function=getattr(library,name);function.restype=result;function.argtypes=args
    version=library.GDALVersionInfo(b'RELEASE_NAME').decode('ascii')
    if version!=rasterio.__gdal_version__:raise BridgeError('DEM_RUNTIME_VERSION_MISMATCH')
    library.GDALAllRegister()
    return library,{'version':version,'dll_sha256':file_sha(path),'api':'GDALDEMProcessing'}
