"""Unit conversion and exact integration over piecewise linear terrain."""
import math

import numpy as np

from ..foundation import BridgeError
from ..io.crs_sidecar import explicit_crs


_VERTICAL={'metre':1.,'foot':.3048,'us_survey_foot':1200/3937}


def _linear_scale(frame,vertical_unit):
    crs=explicit_crs(frame)
    if crs is None:
        horizontal={'metre':1.,'millimetre':.001}.get(frame['unit'])
        if horizontal is None:raise BridgeError('DEM_KNOWN_LINEAR_UNITS: unknown local units cannot define terrain angles')
    else:
        if not crs.is_projected or len(crs.axis_info)<2:raise BridgeError('DEM_PROJECTED_FRAME: reproject angular coordinates to a suitable linear frame first')
        horizontal=crs.axis_info[0].unit_conversion_factor
        if not math.isfinite(horizontal) or horizontal<=0 or not math.isclose(horizontal,crs.axis_info[1].unit_conversion_factor,rel_tol=1e-12):
            raise BridgeError('DEM_AXIS_UNITS: matching known linear XY units required')
    return crs,horizontal/_VERTICAL[vertical_unit]


def _area(a,b,c):
    return abs(float((b[0]-a[0])*(c[1]-a[1])-(b[1]-a[1])*(c[0]-a[0])))*.5


def _positive_volume(vertices):
    # A linear height field crosses each triangle edge at most once. Integrate
    # the positive clipped polygon exactly by a fan, rather than sampling a grid.
    clipped=[]
    for a,b in zip(vertices,np.roll(vertices,-1,axis=0)):
        inside_a,inside_b=a[2]>=0,b[2]>=0
        if inside_a!=inside_b:
            clipped.append(a+(b-a)*(a[2]/(a[2]-b[2])))
        if inside_b:clipped.append(b)
    if len(clipped)<3:return 0.0
    a=clipped[0]
    return math.fsum(_area(a,b,c)*float((a[2]+b[2]+c[2])/3)
                     for b,c in zip(clipped[1:-1],clipped[2:]))


def _metrics(xy,z,tri,base_height=None):
    if base_height is not None and (type(base_height) not in (float,int) or not math.isfinite(base_height)):
        raise BridgeError('INVALID_BASE_HEIGHT')
    xyz=np.column_stack((xy,z))
    area,surface,cut,fill=[],[],[],[]
    for ids in tri.simplices:
        vertices=xyz[ids]
        area.append(_area(*vertices))
        surface.append(float(np.linalg.norm(np.cross(vertices[1]-vertices[0],vertices[2]-vertices[0])))*.5)
        if base_height is not None:
            relative=vertices.copy();relative[:,2]-=base_height
            cut.append(_positive_volume(relative))
            relative[:,2]*=-1
            fill.append(_positive_volume(relative))
    result={'backend':'SciPy/NumPy','counts':{'points':len(xy),'triangles':len(tri.simplices)},
            'planimetric_hull_area':math.fsum(area),'triangulated_surface_area':math.fsum(surface),
            'units':'source XY units; input heights must use the same linear unit'}
    if base_height is not None:result.update(base_height=base_height,cut_volume=math.fsum(cut),fill_volume=math.fsum(fill))
    return result
