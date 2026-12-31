"""Registration-free COM setup and pure selection/table geometry checks.

Only the adapter deals with native children and MapGIS file I/O.
"""
from __future__ import annotations

import io
import json
import math
from pathlib import Path
import shutil
import xml.etree.ElementTree as ET

from pymapgis import reader as native
from shapely import is_ccw, remove_repeated_points, STRtree
from shapely.affinity import affine_transform
from shapely.geometry import LineString, Point, box

from ..foundation import BridgeError, file_sha


def private_com_runtime(program:Path,folder:Path):
    """Local installed DLL copies only; never package them or register COM."""
    profile=json.loads(Path(__file__).resolve().parents[1].joinpath('data').joinpath('com67-profile.json').read_text(encoding='utf8'))
    folder.mkdir()
    namespace='urn:schemas-microsoft-com:asm.v1'
    ET.register_namespace('',namespace)
    root=ET.Element('{'+namespace+'}assembly',{'manifestVersion':'1.0'})
    ET.SubElement(root,'{'+namespace+'}assemblyIdentity',{'name':'Mapgis.Agent.PrivateCom','version':'1.0.0.0','type':'win32','processorArchitecture':'x86'})
    for item in profile['files']:
        source=program/item['name'];target=folder/item['name']
        if not source.is_file() or file_sha(source)!=item['sha256']:raise BridgeError('COM_SDK_BUILD_MISMATCH: '+item['name'])
        shutil.copyfile(source,target)
        if file_sha(target)!=item['sha256'] or file_sha(source)!=item['sha256']:raise BridgeError('COM_SDK_COPY_CHANGED')
        element=ET.SubElement(root,'{'+namespace+'}file',{'name':item['name']})
        for cls in item['classes']:
            ET.SubElement(element,'{'+namespace+'}comClass',{'clsid':cls['clsid'],'threadingModel':'Apartment','tlbid':item['typelib'],'description':cls['name']})
        ET.SubElement(element,'{'+namespace+'}typelib',{'tlbid':item['typelib'],'version':item['version'],'helpdir':''})
    manifest=folder/'private.manifest';ET.ElementTree(root).write(manifest,encoding='utf-8',xml_declaration=True)
    return manifest


def _table(blob,reader,sections,index=None):
    index=native._ATTR_HEADER_INDEX[reader.shapeType] if index is None else index
    start,size=sections[index]
    count,length,fields=native._read_attribute_header(io.BytesIO(blob),start)
    data=start+native._attribute_record_origin(blob[start:start+348],size)[0]
    if count<1 or length<1 or data+count*length>start+size:raise BridgeError('SUBSET_ATTRIBUTE_LAYOUT')
    return index,start,data,count,length


def _subset_matrix(parameters):
    result=[1.,0.,0.,1.,0.,0.];angle=math.radians(parameters['rotation_degrees']);co,si=math.cos(angle),math.sin(angle)
    sx,sy=parameters['scale'];dx,dy=parameters['translation']
    matrices={'scale':[sx,0,0,sy,0,0],'rotate':[co,-si,si,co,0,0],'translate':[1,0,0,1,dx,dy]}
    for key in parameters['order']:
        a,b,d,e,x,y=matrices[key];c,f,g,h,u,v=result
        result=[a*c+b*g,a*f+b*h,d*c+e*g,d*f+e*h,a*u+b*v+x,d*u+e*v+y]
    if any(not math.isfinite(v) for v in result):raise BridgeError('SUBSET_TRANSFORM_MATRIX_RANGE')
    return result


def match_arcs(old, new, regions, matrix):
    """Require a bijection by geometry and selected owner identities."""
    identities = list(old)
    expected=[affine_transform(LineString(a['coordinates']),matrix) if matrix else LineString(a['coordinates']) for a in old.values()]
    tree=STRtree(expected);used=set();arcs=[]
    for nid,actual in new.items():
        geometry=LineString(actual['coordinates']);tolerance=max(1.,*(abs(v) for v in geometry.bounds))*128*math.ulp(1.)
        x0,y0,x1,y1=geometry.bounds;matches=[]
        for index in tree.query(box(x0-tolerance,y0-tolerance,x1+tolerance,y1+tolerance)):
            oid=identities[index];owners=sorted(regions[i] for i in old[oid]['owner_region_ids'] if i in regions)
            if owners!=actual['owner_region_ids']:continue
            other=expected[index]
            if other.equals(geometry) or remove_repeated_points(other,tolerance).equals_exact(remove_repeated_points(geometry,tolerance),tolerance=tolerance,normalize=True):matches.append(oid)
        if len(matches)!=1 or matches[0] in used:raise BridgeError(f'SUBSET_ARC_IDENTITY_AMBIGUOUS: output arc {nid}, matches {matches}')
        oid=matches[0];used.add(oid)
        arcs.append({'source_record_id':oid,'output_record_id':nid})
    if used!=set(old):raise BridgeError('SUBSET_ARC_IDENTITY_MISSING')
    return arcs


def endpoint_map(old, new, arcs, matrix, node_ids):
    """Resolve orientation independently for each copied arc."""
    endpoint_ids={}
    for pair in arcs:
        source_arc=old[pair['source_record_id']];actual=new[pair['output_record_id']]
        if source_arc['node_ids']==[0,0]:
            if source_arc['coordinates'][0]!=source_arc['coordinates'][-1]:raise BridgeError('SUBSET_SOURCE_NODE_IDENTITIES_MISSING')
            endpoint_ids[pair['output_record_id']]=[0,0];continue
        source_points=[Point(source_arc['coordinates'][i]) for i in (0,-1)]
        expected=[affine_transform(g,matrix) if matrix else g for g in source_points]
        output=[Point(actual['coordinates'][i]) for i in (0,-1)]
        tolerance=max(1.,*(abs(v) for g in expected for v in g.coords[0]))*128*math.ulp(1.)
        forward=all(a.equals_exact(b,tolerance=tolerance) for a,b in zip(expected,output))
        backward=all(a.equals_exact(b,tolerance=tolerance) for a,b in zip(expected,reversed(output)))
        if not(forward or backward) or (forward and backward and len(set(source_arc['node_ids']))>1):raise BridgeError('SUBSET_NODE_IDENTITY_AMBIGUOUS: arc endpoints')
        values=source_arc['node_ids'] if forward else list(reversed(source_arc['node_ids']))
        endpoint_ids[pair['output_record_id']]=[node_ids[i] for i in values]
    return endpoint_ids


def mapped_owner_sides(old, new, arcs, regions, nodes, endpoints, reflected):
    """Map the source's ordered WP sides, including owners excluded by selection."""
    sides = {}
    for pair in arcs:
        source, aid = old[pair['source_record_id']], pair['output_record_id']
        if 'owner_sides' not in source:  # Combined append records carry only the merged owner set.
            continue
        owners = tuple(regions.get(owner, 0) for owner in source['owner_sides'])
        start, end = source['node_ids']
        if start == end:
            # Closed arcs have no distinct endpoints. Their winding already
            # includes the effect of both reflection and any native reversal.
            swap = is_ccw(LineString(source['coordinates'])) != is_ccw(LineString(new[aid]['coordinates']))
        else:
            reversed_arc = endpoints[aid][0] != nodes[start]
            swap = reflected != reversed_arc
        sides[aid] = owners[::-1] if swap else owners
    return sides
