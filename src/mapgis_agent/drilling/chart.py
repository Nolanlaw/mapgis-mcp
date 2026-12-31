"""Measured-depth and projected-section drawings from validated surveys."""
from __future__ import annotations

from bisect import bisect_left, bisect_right
from dataclasses import dataclass
import math

import numpy as np
from shapely.geometry import Point, LineString, box, mapping

from ..borehole import borehole_trajectory, validate_intervals, _number
from ..foundation import BridgeError


def _text(value,label):
    if not isinstance(value,str) or not value.strip():raise BridgeError('BOREHOLE_TEXT: '+label)
    try:encoded=value.encode('gbk')
    except UnicodeEncodeError as error:raise BridgeError('BOREHOLE_TEXT: native labels require GBK text; '+label) from error
    if b'\0' in encoded or len(encoded)>1024:raise BridgeError('BOREHOLE_TEXT: nonempty text at most1024GBK bytes without NUL; '+label)


@dataclass(frozen=True)
class Layout:
    mode: str
    font: float
    width: float
    vscale: float
    hscale: float | None = None
    spacing: float | None = None
    origin: np.ndarray | None = None
    direction: np.ndarray | None = None


def _section_layout(parameters, font, width, vscale):
    hscale=parameters.get('horizontal_scale');reference=parameters.get('reference_elevation');step=parameters.get('sample_step_md');section=parameters.get('section')
    if not all(_number(v) for v in (hscale,reference,step)) or hscale<=0 or step<=0:raise BridgeError('BOREHOLE_SECTION: explicit positive horizontal scale/sample step and finite reference elevation required')
    if not isinstance(section,dict) or set(section)!={'start','end','max_crossline_distance'}:raise BridgeError('BOREHOLE_SECTION')
    if any(not isinstance(section[k],list) or len(section[k])!=2 or not all(_number(v) for v in section[k]) for k in ('start','end')):
        raise BridgeError('BOREHOLE_SECTION: finite start/end in original horizontal metre frame')
    origin=np.array(section['start'],dtype=float);vector=np.array(section['end'],dtype=float)-origin;length=float(np.linalg.norm(vector))
    if not length>0 or not _number(section['max_crossline_distance']) or section['max_crossline_distance']<0:raise BridgeError('BOREHOLE_SECTION: distinct start/end and nonnegative sampled crossline distance tolerance')
    direction=vector/length
    return Layout('section', font, width, vscale, hscale, origin=origin, direction=direction)


def _layout(parameters):
    common={'mode','title','vertical_scale','column_width_mm','font_mm','tick_interval_metres','lithology_styles','font_zh','font_en'}
    mode=parameters.get('mode') if isinstance(parameters,dict) else None
    extra={'column_spacing_mm'} if mode=='columns' else {'horizontal_scale','reference_elevation','sample_step_md','section'}
    if mode not in {'columns','section'} or set(parameters)-common-extra or not (common-{'font_zh','font_en'})<=set(parameters):raise BridgeError('BOREHOLE_CHART_PARAMETERS')
    for key in ('vertical_scale','column_width_mm','font_mm','tick_interval_metres'):
        if not _number(parameters[key]) or parameters[key]<=0:raise BridgeError('BOREHOLE_CHART_PARAMETERS: positive '+key+' required')
    font=float(parameters['font_mm']);width=float(parameters['column_width_mm']);vscale=float(parameters['vertical_scale'])
    if not 1<=font<=12 or not 1<=width<=100:raise BridgeError('BOREHOLE_CHART_PARAMETERS: font1..12mm and graphic track width1..100mm')
    for key in ('font_zh','font_en'):
        if type(parameters.get(key,1 if key=='font_zh' else 0)) is not int or not 0<=parameters.get(key,1 if key=='font_zh' else 0)<=255:raise BridgeError('BOREHOLE_CHART_PARAMETERS: native font ID0..255')
    _text(parameters['title'],'title')
    styles=parameters['lithology_styles']
    if not isinstance(styles,dict) or not styles:raise BridgeError('BOREHOLE_LITHOLOGY: explicit unit-to-native-region-style mapping required')
    if mode=='columns':
        spacing=parameters.get('column_spacing_mm')
        if not _number(spacing) or spacing<width+12*font:raise BridgeError('BOREHOLE_CHART_PARAMETERS: column spacing must leave an explicit label track')
        return Layout(mode, font, width, vscale, spacing=spacing)
    return _section_layout(parameters, font, width, vscale)


def _drawing(features, parameters, font):
    def add(kind,geometry,properties,style,text=None):
        feature={'type':'Feature','id':str(len(features[kind]['features'])+1),'geometry':mapping(geometry),'properties':properties,'style':style}
        if text is not None:_text(text,'annotation');feature['text']=text
        features[kind]['features'].append(feature)
    line_style={'linetype':1,'aux_linetype':0,'color':1,'width':.18}
    text_style={'color':1,'height':font,'width':font*.8,'font_zh':parameters.get('font_zh',1),'font_en':parameters.get('font_en',0)}
    def label(x,y,text,hole='',role='label',unit=''):
        add('POINT',Point(x,y),{'HOLE':hole,'ROLE':role,'UNIT':unit},text_style,text)
    def line(points,hole='',role='axis'):
        if len(points)>1 and any(a!=b for a,b in zip(points,points[1:])):add('LINE',LineString(points),{'HOLE':hole,'ROLE':role},line_style)
    return add, label, line


def _sample_hole(hole, frame, parameters, ids, sample_count, total_intervals):
    if not isinstance(hole,dict) or not {'id','collar','survey','intervals'}<=set(hole)<={'id','collar','survey','intervals','source_rows','unlogged_intervals'}:raise BridgeError('BOREHOLE_DATA: hole id/collar/survey/intervals required')
    identity=hole['id'];_text(identity,'hole ID')
    if identity in ids:raise BridgeError('BOREHOLE_DUPLICATE: '+identity)
    ids.add(identity)
    # Only the MDs are needed to plan the sampling grid. The trajectory
    # solver validates the full station model once, with all queries present.
    survey = hole['survey']
    if (not isinstance(survey, list) or not 2 <= len(survey) <= 10000
            or any(not isinstance(s, dict) or not _number(s.get('md')) for s in survey)):
        raise BridgeError('BOREHOLE_SURVEY: ordered stations with finite measured depth required')
    if survey[0]['md'] != 0 or any(a['md'] >= b['md'] for a, b in zip(survey, survey[1:])):
        raise BridgeError('BOREHOLE_SURVEY: measured depth must start at zero and strictly increase')
    total = float(survey[-1]['md'])
    styles = parameters['lithology_styles']
    step = parameters.get('sample_step_md')
    intervals,gaps=validate_intervals(hole['intervals'],total);total_intervals+=len(intervals)
    if total_intervals>10000:raise BridgeError('BOREHOLE_CAPACITY: at most10000 logged intervals')
    for item in intervals:
        _text(item['unit'],'unit')
        if item['unit'] not in styles or not isinstance(styles[item['unit']],dict):raise BridgeError('BOREHOLE_LITHOLOGY: missing explicit style for '+item['unit'])
    query={v for item in [*intervals,*gaps] for v in (item['top'],item['base'],(item['top']+item['base'])/2)}|{s['md'] for s in hole['survey']}
    if parameters['mode'] == 'section':
        count=math.ceil(total/step)+1
        if count>50000:raise BridgeError('BOREHOLE_CAPACITY: reduce sampled MD count or split the drawing')
        query.update(np.linspace(0,total,count).tolist())
    query=sorted(query)
    if sample_count + len(query)>100000:raise BridgeError('BOREHOLE_CAPACITY: at most100000 sampled positions per drawing')
    result = borehole_trajectory(survey, hole['collar'], frame, query_mds=query)
    return intervals, gaps, query, result, total_intervals


def _project_samples(identity, index, result, layout, parameters):
    section = parameters.get('section')
    reference = parameters.get('reference_elevation')
    mode, origin, direction = layout.mode, layout.origin, layout.direction
    vscale, hscale, spacing = layout.vscale, layout.hscale, layout.spacing
    positions, maximum_offset = {}, 0.
    for row in result['query_samples']:
        sample={'hole_id':identity,**row}
        if mode=='section':
            delta=np.array([row['easting'],row['northing']])-origin;station=float(delta@direction);offset=float(direction[0]*delta[1]-direction[1]*delta[0])
            maximum_offset=max(maximum_offset,abs(offset));sample.update(section_distance=station,crossline_offset=offset)
            if abs(offset)>section['max_crossline_distance']+1e-9:raise BridgeError('BOREHOLE_SECTION_OFFSET: sampled well position outside the explicit section-plane tolerance; '+identity)
            sample.update(drawing_x=station*1000/hscale,drawing_y=(row['elevation']-reference)*1000/vscale)
        else:sample.update(drawing_x=index*spacing,drawing_y=-row['md']*1000/vscale)
        positions[row['md']]=sample
    return positions, maximum_offset


def _draw_hole(hole, index, query, positions, result, layout, drawing):
    identity = hole['id']
    mode, font, width, vscale, spacing = layout.mode, layout.font, layout.width, layout.vscale, layout.spacing
    add, label, line = drawing
    total = result['survey_samples'][-1]['md']
    if mode=='columns':
        x=index*spacing;line([(x,0),(x,-total*1000/vscale)],identity,'column_edge');line([(x+width,0),(x+width,-total*1000/vscale)],identity,'column_edge')
        label(x,2*font,identity,identity,'hole_name');label(x,3.8*font,f"孔口高程 {hole['collar']['elevation']:g} m",identity,'collar')
        label_x=x+width+font
    else:
        points=[(positions[m]['drawing_x'],positions[m]['drawing_y']) for m in query];line(points,identity,'trajectory')
        collar=positions[0.];label(collar['drawing_x'],collar['drawing_y']+2*font,identity,identity,'hole_name')
        label_x=max(p[0] for p in points)+width+font
        for station in result['survey_samples']:
            p=positions[station['md']];add('POINT',Point(p['drawing_x'],p['drawing_y']),{'HOLE':identity,'ROLE':'survey_station','UNIT':''},
                {'point_type':2,'radius_mm':.7,'border_color':1,'filled':1,'color':1})
    return label_x


def _draw_log(identity, index, intervals, gaps, query, positions, layout, styles, drawing, label_x, unlogged):
    mode, font, width, vscale, spacing = layout.mode, layout.font, layout.width, layout.vscale, layout.spacing
    add, label, line = drawing
    pending=[]
    for item in intervals:
        top,bottom,unit=item['top'],item['base'],item['unit'];middle=positions[(top+bottom)/2]
        if mode=='columns':geometry=box(index*spacing,-bottom*1000/vscale,index*spacing+width,-top*1000/vscale)
        else:
            path=[(positions[m]['drawing_x'],positions[m]['drawing_y']) for m in query[bisect_left(query, top):bisect_right(query, bottom)]]
            curve=LineString(path)
            if curve.length<=1e-10:raise BridgeError('BOREHOLE_SECTION_COLLAPSED: projected interval has no drawable length; '+identity)
            geometry=curve.buffer(width/2,cap_style='flat',join_style='mitre')
        if geometry.is_empty or not geometry.is_valid:raise BridgeError('BOREHOLE_CHART_GEOMETRY')
        add('POLYGON',geometry,{'HOLE':identity,'MD_TOP':top,'MD_BASE':bottom,'UNIT':unit},styles[unit])
        for poly in (list(geometry.geoms) if hasattr(geometry,'geoms') else [geometry]):
            line(list(poly.exterior.coords),identity,'interval_border')
            for ring in poly.interiors:line(list(ring.coords),identity,'interval_border')
        pending.append((middle['drawing_y'],middle['drawing_x']+(width if mode=='columns' else width/2),f'{unit} {top:g}-{bottom:g} m',unit))
    for gap in gaps:
        unlogged.append({'hole_id':identity,**gap});middle=positions[(gap['top']+gap['base'])/2]
        pending.append((middle['drawing_y'],middle['drawing_x']+(width if mode=='columns' else width/2),f"未编录 {gap['top']:g}-{gap['base']:g} m",''))
    last_y=math.inf
    for center_y,start_x,text,unit in sorted(pending,reverse=True):
        y=min(center_y,last_y-1.6*font);last_y=y;label(label_x,y-font*.4,text,identity,'interval_label' if unit else 'unlogged_label',unit)
        line([(start_x,center_y),(label_x-font*.3,y)],identity,'label_leader')


def _draw_axes(samples, layout, maximum_depth, parameters, drawing):
    mode, font, width, vscale, hscale = layout.mode, layout.font, layout.width, layout.vscale, layout.hscale
    reference = parameters.get('reference_elevation')
    _, label, line = drawing
    all_points=[(v['drawing_x'],v['drawing_y']) for v in samples];xmin=min(p[0] for p in all_points);xmax=max(p[0] for p in all_points);ymin=min(p[1] for p in all_points);ymax=max(p[1] for p in all_points)
    axis_x=xmin-width-font*4
    if mode=='columns':
        line([(axis_x,0),(axis_x,-maximum_depth*1000/vscale)])
        ticks=math.floor(maximum_depth/parameters['tick_interval_metres'])+1
        if ticks>2000:raise BridgeError('BOREHOLE_CHART_TICKS')
        for i in range(ticks):
            value=i*parameters['tick_interval_metres'];y=-value*1000/vscale;line([(axis_x-font,y),(axis_x,y)]);label(axis_x-font*5,y-font*.4,f'{value:g}',role='depth_tick')
        label(axis_x-font*5,font*4,'测深 / m',role='axis_name');scale_note=f'测深比例 1:{vscale:g}；水平为排版间距'
    else:
        line([(axis_x,ymin),(axis_x,ymax)]);line([(axis_x,ymin-font*5),(xmax+width,ymin-font*5)])
        low=min(v['elevation'] for v in samples);high=max(v['elevation'] for v in samples);tick=parameters['tick_interval_metres']
        count=math.floor(high/tick)-math.ceil(low/tick)+1
        if count>2000:raise BridgeError('BOREHOLE_CHART_TICKS')
        for i in range(math.ceil(low/tick),math.floor(high/tick)+1):
            value=i*tick;y=(value-reference)*1000/vscale;line([(axis_x-font,y),(axis_x,y)]);label(axis_x-font*5,y-font*.4,f'{value:g}',role='elevation_tick')
        label(axis_x-font*5,ymax+font*2,'高程 / m',role='axis_name')
        lo=min(v['section_distance'] for v in samples);hi=max(v['section_distance'] for v in samples)
        if math.floor(hi/tick)-math.ceil(lo/tick)>2000:raise BridgeError('BOREHOLE_CHART_TICKS')
        for i in range(math.ceil(lo/tick),math.floor(hi/tick)+1):
            value=i*tick;x=value*1000/hscale;line([(x,ymin-font*5),(x,ymin-font*6)]);label(x-font,ymin-font*8,f'{value:g}',role='section_tick')
        label(axis_x,ymin-font*12,'剖面距离 / m',role='axis_name');scale_note=f'H 1:{hscale:g}  V 1:{vscale:g}  VE {hscale/vscale:g}x；点为测斜站，曲线为最小曲率模型'
    label(axis_x,ymax+font*9,parameters['title'],role='title')
    label(axis_x,ymin-font*16,scale_note,role='scale_note')
    label(axis_x,ymin-font*18,'未编录留白；孔间未进行地层对比',role='missingness_note')


def chart_spec(data, frame, parameters, sources):
    layout = _layout(parameters)
    mode, width, vscale, hscale = layout.mode, layout.width, layout.vscale, layout.hscale
    holes=data.get('holes')
    if not isinstance(holes,list) or not 1<=len(holes)<=100:raise BridgeError('BOREHOLE_CAPACITY:1..100 holes per drawing')
    features={k:{'type':'FeatureCollection','features':[]} for k in ('POINT','LINE','POLYGON')};normalized=[];unlogged=[];samples=[];ids=set();total_intervals=0
    drawing = _drawing(features, parameters, layout.font)
    maximum_depth = maximum_offset = 0.
    for index, hole in enumerate(holes):
        intervals, gaps, query, result, total_intervals = _sample_hole(
            hole, frame, parameters, ids, len(samples), total_intervals)
        identity = hole['id']
        maximum_depth = max(maximum_depth, result['survey_samples'][-1]['md'])
        positions, offset = _project_samples(identity, index, result, layout, parameters)
        samples.extend(positions.values())
        maximum_offset = max(maximum_offset, offset)
        label_x = _draw_hole(hole, index, query, positions, result, layout, drawing)
        _draw_log(identity, index, intervals, gaps, query, positions, layout,
                  parameters['lithology_styles'], drawing, label_x, unlogged)
        normalized.append({'id':identity,'collar':dict(hole['collar']),'survey':hole['survey'],'intervals':intervals,'source_rows':hole.get('source_rows',{}),
            'survey_samples':result['survey_samples']})
    if not features['POLYGON']['features']:raise BridgeError('BOREHOLE_LITHOLOGY: no logged intervals to draw')
    _draw_axes(samples, layout, maximum_depth, parameters, drawing)
    return {'features':features,'normalized_holes':normalized,'trajectory_samples':samples,'unlogged_intervals':unlogged,'sources':sources,'coordinate_frame':frame,
        'drawing_contract':{'vertical_basis':'measured_depth' if mode=='columns' else 'elevation','horizontal_basis':'layout_spacing' if mode=='columns' else 'signed_projection_on_declared_straight_section_plane',
            'drawing_unit':'millimetre','horizontal_scale':hscale,'vertical_scale':vscale,'vertical_exaggeration':None if hscale is None else hscale/vscale,
            'reference_elevation':parameters.get('reference_elevation'),'graphic_track_width_mm':width,'track_width_is_borehole_diameter':False,
            'sample_step_md':parameters.get('sample_step_md'),'maximum_sampled_crossline_distance_metres':maximum_offset,'native_3d_file':False,
            'cross_hole_geology_inferred':False,'unlogged_gaps_filled':False,'minimum_curvature_is_interpolation':True}}
