"""Editable native drillhole columns/sections, with literal source/result tables."""
from __future__ import annotations
import json,os,re,shutil
from pathlib import Path
import psutil
from .foundation import BridgeError, file_sha, json_text, sha
from .tables import write_literal_workbook as _workbook
from .core import Bridge
from .borehole import _frame
from .drilling.chart import chart_spec
from .borehole_tables import read_borehole_workbook
from .artifacts import begin_bundle,finish_bundle,fail_bundle,reconcile_bundle
from .creation import prepare_creation
from .native_backend import backend_configuration,prepare_native_operation,reconcile_native_request,native_file_info


def _data(data):
    if not isinstance(data,dict):raise BridgeError('BOREHOLE_DATA')
    if 'workbook' in data:
        if not {'workbook','coordinate_frame'}<=set(data)<={'workbook','coordinate_frame','sort_by_depth'}:raise BridgeError('BOREHOLE_DATA')
        source=data['workbook']
        if not isinstance(source,dict) or set(source)!={'file','expected_sha256','tables'}:raise BridgeError('BOREHOLE_WORKBOOK')
        result=read_borehole_workbook(source['file'],source['expected_sha256'],source['tables'],data['coordinate_frame'],sort_by_depth=data.get('sort_by_depth',False))
        return result,[{'file':result['source']['file'],'sha256':result['source']['sha256']}]
    if set(data)!={'holes','coordinate_frame'}:raise BridgeError('BOREHOLE_DATA: inline holes/frame or an explicit workbook binding required')
    return data,[]


def borehole_chart_spec(data,parameters):
    data,sources=_data(data);frame=_frame(data.get('coordinate_frame'))
    return chart_spec(data, frame, parameters, sources)


def _sheets(spec):
    result={'孔口':[['孔号','东坐标_m','北坐标_m','高程_m','源行号']],'测斜':[['孔号','测深_m','倾斜角_deg','方位角_deg','源行号']],
        '分层':[['孔号','顶深_m','底深_m','地层','说明','源行号']],'轨迹采样':[['孔号','测深_m','TVD_m','东坐标_m','北坐标_m','高程_m','剖面距离_m','侧向偏距_m','图面X_mm','图面Y_mm']],
        '未编录':[['孔号','顶深_m','底深_m']],'说明':[['项目','值'],['坐标约定',json_text(spec['coordinate_frame'])],['图面约定',json_text(spec['drawing_contract'])]]}
    for hole in spec['normalized_holes']:
        source=hole['source_rows'];c=hole['collar'];result['孔口'].append([hole['id'],c['easting'],c['northing'],c['elevation'],source.get('collar','')])
        for i,row in enumerate(hole['survey']):result['测斜'].append([hole['id'],row['md'],row['inclination'],row['azimuth'],source.get('surveys',['']*len(hole['survey']))[i]])
        for i,row in enumerate(hole['intervals']):result['分层'].append([hole['id'],row['top'],row['base'],row['unit'],row['description'],source.get('intervals',['']*len(hole['intervals']))[i]])
    for row in spec['trajectory_samples']:result['轨迹采样'].append([row['hole_id'],row['md'],row['true_vertical_depth'],row['easting'],row['northing'],row['elevation'],
        row.get('section_distance',''),row.get('crossline_offset',''),row['drawing_x'],row['drawing_y']])
    for row in spec['unlogged_intervals']:result['未编录'].append([row['hole_id'],row['top'],row['base']])
    return result


def _advance(bridge,request_id,stage,spec,parameters,template,recovered=False):
    _,bas=backend_configuration(bridge.root);encoder=Bridge(stage/'encoder')
    config=encoder.root/'config.local.json';expected=json_text({'mapgis_installation':str(bas.parent.parent),'native_backend_legacy_dep_compatibility':True})
    if config.exists() and config.read_text(encoding='utf8')!=expected:raise BridgeError('BOREHOLE_ENCODER_CONFIG_CHANGED')
    if not config.exists():config.write_text(expected,encoding='utf8')
    files=stage/'files';files.mkdir(exist_ok=True);name=Path(template['name']);native={};saves={};frame={'kind':'local','name':'Borehole chart drawing plane','unit':'millimetre','axis_order':'xy','reference_sha256':file_sha(stage/'chart-spec.json')}
    for kind,suffix in [('POLYGON','.wp'),('LINE','.wl'),('POINT','.wt')]:
        identity=kind.lower();prepare_creation(encoder,spec['features'][kind],{'name':'chart'+suffix,'crs':frame,'map_scale':1},identity+'-encode')
        source=encoder.apply(identity+'-encode');child_id=identity+'-save'
        with encoder.connect() as db:old=db.execute('SELECT state FROM commands WHERE id=?',(child_id,)).fetchone()
        if old and old['state'] in {'RUNNING','FAILED'}:prepare=reconcile_native_request(encoder,child_id)
        else:prepare=prepare_native_operation(encoder,'resave',source['output'],source['candidate_sha256'],{},child_id)
        saved=encoder.apply(child_id);target=files/name.with_suffix(suffix).name
        if target.exists():
            if file_sha(target)!=saved['candidate_sha256']:raise BridgeError('BOREHOLE_RECOVERY_FILE_CHANGED')
        else:shutil.copyfile(saved['output'],target)
        info = native_file_info(bridge.root, str(target), saved['candidate_sha256'])
        # native_file_info already compares BAS60 with the independent file reader.
        if info['active'] != len(spec['features'][kind]['features']):
            raise BridgeError('BOREHOLE_NATIVE_COUNT')
        native[kind]=info
        saves[kind]=saved['native_execution']
    workbook=files/name.with_suffix('.xlsx').name;_workbook(workbook,_sheets(spec))
    metadata={'backend':'wellpathpy/SciPy minimum curvature, existing native WT/WL/WP encoder and original BAS60 save/reopen','native_files':native,'native_saves':saves,
        'drawing_contract':spec['drawing_contract'],'feature_counts':{k:len(v['features']) for k,v in spec['features'].items()},
        'unlogged_intervals':spec['unlogged_intervals'],'source_preserved':True,'mouse_or_keyboard_input':False,'replayed':False,'reconciled_after_interruption':recovered,
        'scope':'Editable2D drawing from explicit drillhole surveys and logs; no subsurface correlation or native3D-file inference'}
    sidecar=files/name.with_suffix('.json').name;body=json_text({'schema':'mapgis-agent/borehole-chart/1','input_frame':spec['coordinate_frame'],
        'parameters':parameters,'drawing_contract':spec['drawing_contract'],'holes':spec['normalized_holes'],'unlogged_intervals':spec['unlogged_intervals'],
        'members':{f.name:file_sha(f) for f in files.iterdir() if f.suffix.lower() in ('.wt','.wl','.wp','.xlsx')},'source_files':spec['sources']})
    if sidecar.exists() and sidecar.read_text(encoding='utf8')!=body:raise BridgeError('BOREHOLE_RECOVERY_METADATA_CHANGED')
    if not sidecar.exists():sidecar.write_text(body,encoding='utf8')
    return finish_bundle(bridge,request_id,files,metadata)


def prepare_borehole_chart(bridge,data,parameters,template,request_id):
    if not isinstance(template,dict) or set(template)!={'name'} or not isinstance(template['name'],str) or not re.fullmatch(r'[a-z][a-z0-9_-]{0,40}\.wp',template['name']):raise BridgeError('BOREHOLE_TEMPLATE: lowercase ASCII WP basename required')
    request_id=bridge.request_id(request_id);backend_configuration(bridge.root);spec=borehole_chart_spec(data,parameters)
    spec_bytes = json_text(spec).encode('utf8')
    payload={'operation':'geology.borehole_chart','data':data,'parameters':parameters,'template':template,'chart_protocol':1,
        'chart_spec_sha256':sha(spec_bytes)};encoded=json_text(payload).encode('utf8')
    intent=bridge.destination_path(bridge.root/'work/borehole-intents'/(sha(request_id.encode())+'.json'));intent.parent.mkdir(parents=True,exist_ok=True)
    if intent.exists() and intent.read_bytes()!=encoded:raise BridgeError('REQUEST_ID_CONFLICT')
    if not intent.exists():
        with intent.open('xb') as stream:stream.write(encoded)
    stage,receipt,new=begin_bundle(bridge,payload,request_id,[{'file':str(intent),'sha256':sha(encoded)},*spec['sources']],template['name'])
    if not new:return receipt
    try:
        owner=psutil.Process();(stage/'producer.json').write_text(json_text({'pid':os.getpid(),'start':owner.create_time(),'executable':owner.exe()}),encoding='utf8')
        (stage/'chart-spec.json').write_bytes(spec_bytes)
        return _advance(bridge,request_id,stage,spec,parameters,template)
    except Exception as error:fail_bundle(bridge,request_id,error);raise


def reconcile_borehole_chart(bridge,request_id):
    receipt=bridge.status(request_id);stage=Path(receipt['stage'])
    if receipt['state'] not in {'RUNNING','FAILED'} or (stage/'complete.json').is_file():return reconcile_bundle(bridge,request_id)
    if receipt['state']=='RUNNING':
        owner=json.loads((stage/'producer.json').read_text(encoding='utf8'))
        try:
            process=psutil.Process(owner['pid'])
            if abs(process.create_time()-owner['start'])<.01 and process.exe()==owner['executable']:raise BridgeError('ARTIFACT_PRODUCER_RUNNING')
        except psutil.NoSuchProcess:pass
    for source in receipt['sources']:
        if file_sha(Path(source['file']))!=source['sha256']:raise BridgeError('STALE_SOURCE')
    payload=receipt['payload'];spec_file=stage/'chart-spec.json'
    if file_sha(spec_file)!=payload['chart_spec_sha256']:raise BridgeError('BOREHOLE_RECOVERY_SPEC_CHANGED')
    spec=json.loads(spec_file.read_text(encoding='utf8'))
    return _advance(bridge,request_id,stage,spec,payload['parameters'],payload['template'],True)
