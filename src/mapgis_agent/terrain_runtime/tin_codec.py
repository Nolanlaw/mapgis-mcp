"""Native TIN interchange, topology validation and verified readback."""
from __future__ import annotations

import json
import math
import shutil
import struct
import tempfile
from pathlib import Path
from types import SimpleNamespace

import numpy as np
from shapely.geometry import MultiPoint, Polygon

from ..foundation import BridgeError, file_sha
from ..native_backend import backend_configuration, _run_child
from ..native_paths import NativePathAlias
from .terrain_metrics import _linear_scale, _metrics


POINT=np.dtype([('x','<f8'),('y','<f8'),('z','<f8'),('reserved','<u2'),('state','i1'),('pad','u1')])
TRIANGLE=np.dtype([('vertices','<i4',(3,)),('neighbors','<i4',(3,)),('state','i1'),('pad','u1')])


def _tin_frame(path,digest):
    sources=[{'file':str(path),'sha256':digest}];sidecar=path.with_name(path.name+'.json')
    if not sidecar.is_file():return None,sources
    frame=json.loads(sidecar.read_text(encoding='utf8'))
    if frame.get('schema')!='mapgis-agent/tin/1' or frame.get('tin_sha256')!=digest:raise BridgeError('TIN_METADATA_MISMATCH')
    _linear_scale(frame['crs'],frame['vertical_unit'])
    return frame,sources+[{'file':str(sidecar),'sha256':file_sha(sidecar)}]


def _model(path):
    raw=path.read_bytes()
    if len(raw)<16:raise BridgeError('TIN_READBACK_HEADER')
    magic,n,m=struct.unpack_from('<8s2I',raw)
    if magic!=b'MGNT0001' or not 3<=n<=100000 or not 1<=m<=200000 or len(raw)!=16+(n+1)*28+(m+1)*26:
        raise BridgeError('TIN_READBACK_PROFILE')
    points=np.frombuffer(raw,dtype=POINT,count=n+1,offset=16)[1:].copy()
    triangles=np.frombuffer(raw,dtype=TRIANGLE,count=m+1,offset=16+(n+1)*28)[1:].copy()
    xyz=np.column_stack([points[k] for k in ('x','y','z')]);vertices=triangles['vertices']-1
    if (not np.all(np.isfinite(xyz)) or np.any(np.abs(xyz[:,2])>=3.4e18) or np.any(points['state']!=1)
            or np.any(triangles['state']!=1) or vertices.min()<0 or vertices.max()>=n
            or triangles['neighbors'].min()<0 or triangles['neighbors'].max()>m):raise BridgeError('TIN_RECORD_PROFILE')
    if len(set(map(tuple,xyz[:,:2])))!=n:raise BridgeError('TIN_DUPLICATE_VERTICES')
    faces=xyz[vertices,:2];a=faces[:,1]-faces[:,0];b=faces[:,2]-faces[:,0]
    signed=a[:,0]*b[:,1]-a[:,1]*b[:,0]
    if np.any(signed==0) or len(set(tuple(sorted(v)) for v in vertices))!=m:raise BridgeError('TIN_DEGENERATE_FACE')
    edges={};adjacent=[set() for _ in range(m)]
    for i,row in enumerate(vertices):
        for u,v in zip(row,np.roll(row,-1)):
            edge=tuple(sorted((int(u),int(v))));owners=edges.setdefault(edge,[]);owners.append(i)
            if len(owners)>2:raise BridgeError('TIN_NONMANIFOLD_EDGE')
    for owners in edges.values():
        if len(owners)==2:
            a,b=owners;adjacent[a].add(b+1);adjacent[b].add(a+1)
    if any({int(j) for j in row if j}!=adjacent[i] for i,row in enumerate(triangles['neighbors'])):
        raise BridgeError('TIN_NEIGHBOR_GEOMETRY_MISMATCH')
    for i,row in enumerate(vertices):
        for j,(u,v) in enumerate(zip(row,np.roll(row,-1))):
            owners=edges[tuple(sorted((int(u),int(v))))]
            other=next((k+1 for k in owners if k!=i),0)
            if int(triangles['neighbors'][i,j])!=other:raise BridgeError('TIN_NEIGHBOR_EDGE_ORDER')
    hull=MultiPoint(xyz[:,:2]).convex_hull;area=float(np.abs(signed).sum()/2)
    from shapely.ops import unary_union
    coverage=unary_union([Polygon(row) for row in faces]);coverage_area=float(coverage.area)
    if not math.isclose(area,coverage_area,rel_tol=1e-10,abs_tol=1e-10):raise BridgeError('TIN_OVERLAPPING_FACES')
    angles=[]
    for i in range(3):
        u=faces[:,(i+1)%3]-faces[:,i];v=faces[:,(i+2)%3]-faces[:,i]
        cosine=np.sum(u*v,axis=1)/(np.linalg.norm(u,axis=1)*np.linalg.norm(v,axis=1))
        angles.append(np.degrees(np.arccos(np.clip(cosine,-1,1))))
    metrics={'point_count':n,'triangle_count':m,'edge_count':len(edges),'boundary_edges':sum(len(v)==1 for v in edges.values()),
        'bounds':[float(xyz[:,0].min()),float(xyz[:,1].min()),float(xyz[:,0].max()),float(xyz[:,1].max())],
        'height_range':[float(xyz[:,2].min()),float(xyz[:,2].max())],'planar_area':area,'convex_hull_area':float(hull.area),
        'fills_convex_hull':math.isclose(area,hull.area,abs_tol=1e-8,rel_tol=1e-10),
        'minimum_angle_degrees':float(np.min(angles)),'neighbors_match_shared_edges':True,
        'coverage_area':coverage_area,'overlapping_faces':False,'unused_nodes':int(n-len(np.unique(vertices)))}
    return xyz,vertices,edges,metrics


def tin_path(alias, filename):
    """Keep a short drive mapping if resolving TEMP expanded its real path.

    NativePathAlias owns the junction. The TIN DLL has a 70-byte path limit
    even for that junction. Only use a shorter spelling of the same directory.
    """
    path = alias.path / filename
    if len(str(path).encode('gbk')) > 70:
        mapped = Path(tempfile.gettempdir()) / alias.path.name
        if mapped.is_junction() and mapped.samefile(alias.path):
            path = mapped / filename
    if len(str(path).encode('gbk')) > 70:
        raise BridgeError('NATIVE_ALIAS_PATH_TOO_LONG: TIN requires a short TEMP path (70 bytes)')
    return str(path)


def _read_native(root,path,folder):
    executable,bas=backend_configuration(root);folder.mkdir()
    with path.open('rb') as stream:signature=stream.read(4)
    if path.stat().st_size>64_000_000 or signature!=b'WTIN':raise BridgeError('TIN_FILE_PROFILE: bounded MapGIS WTIN required')
    snapshot=folder/'model.tin';shutil.copyfile(path,snapshot);before=file_sha(path)
    if file_sha(snapshot)!=before:raise BridgeError('STALE_SOURCE')
    with NativePathAlias(folder) as alias:
        host,events=_run_child([str(executable),'terrain','tin.inspect',str(bas.parent/'W60_Tin.dll'),
            tin_path(alias, 'model.tin'),tin_path(alias, 'model.bin')],folder,'native-tin-read.json')
    xyz,vertices,edges,metrics=_model(folder/'model.bin')
    event=next((e for e in events if e['event']=='tin'),None)
    if not event or event['points']!=len(xyz) or event['triangles']!=len(vertices):raise BridgeError('TIN_READBACK_COUNTS')
    if file_sha(path)!=before or file_sha(snapshot)!=before:raise BridgeError('STALE_DURING_TIN_READ')
    return xyz,vertices,edges,metrics,host


def _measure(xyz,vertices,frame,base_height):
    if frame is None:
        if base_height is not None:raise BridgeError('TIN_UNIT_METADATA_REQUIRED: bind elevation/XY units before area/volume analysis')
        return {}
    _,scale=_linear_scale(frame['crs'],frame['vertical_unit'])
    if base_height is not None and (type(base_height) not in (int,float) or not math.isfinite(base_height)):raise BridgeError('INVALID_BASE_HEIGHT')
    result=_metrics(xyz[:,:2],xyz[:,2]/scale,SimpleNamespace(simplices=vertices),None if base_height is None else base_height/scale)
    output={'surface_area':result['triangulated_surface_area'],'units':'area in declared XY units squared; volume in XY units cubed',
        'vertical_to_xy_scale':1/scale}
    if base_height is not None:output.update(base_height=base_height,base_height_unit=frame['vertical_unit'],cut_volume=result['cut_volume'],fill_volume=result['fill_volume'])
    return output
