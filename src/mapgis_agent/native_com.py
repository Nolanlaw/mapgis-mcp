"""Guarded installed SDK operations in the existing private native worker.

The 6.7 SDK's attribute reader is incompatible with some saved tables, and
CopyMapParam omits tail fields. Geometry uses native CopyList; the full saved
map parameters and primary attributes come from the verified source bytes.
Known WP arc/node records follow uniquely checked physical topology maps;
BAS60 save and independent reopen validate the repaired owned candidate.
"""
from __future__ import annotations
import io,math,re,shutil,struct,uuid
from pathlib import Path
from pymapgis import reader as native
from .artifacts import begin_bundle,finish_bundle,fail_bundle
from .native_business.reconcile_helpers import record_producer, recover_native
from .foundation import BridgeError, file_sha, json_text, sha
from .io.native import annotation_text, native_ids
from .snapshot import read_native
from .creation import _replace_sections
from .comparison import _extract_attributes,_extract_style,_diff_dicts
from .native_backend import backend_configuration,_run_child,_invoke,_validate,KINDS
from .native_paths import NativePathAlias
from .native_business.append import finish_native_append, prepare_append
from .native_business.com_common import _subset_matrix, _table, private_com_runtime
from .native_business.com_io import _wp_copy_mapping, invoke_com as _invoke_com
from .topology import validate_wp_topology, _wp_arc_records
from shapely.affinity import affine_transform
from shapely import remove_repeated_points


def _restore_primary_attributes(source:Path,candidate:Path,mapping:list[dict]):
    original,reader,sections=read_native(source);current=candidate.read_bytes()
    # Inspect the native section envelope before repairing its known-bad table;
    # the strict row reader correctly rejects that table's damaged active flags.
    if len(current)<817 or current[:8]!=original[:8]:raise BridgeError('SUBSET_NATIVE_TYPE_CHANGED')
    table=struct.unpack_from('<i',current,12)[0]
    if table<16 or table+160>len(current):raise BridgeError('SUBSET_NATIVE_SECTION_TABLE')
    entries=native._read_header_entries(io.BytesIO(current),table,16)
    if any(offset<0 or size<0 or offset+size>len(current) for offset,size in entries):raise BridgeError('SUBSET_NATIVE_SECTION_RANGE')
    index,start,data,count,length=_table(original,reader,sections)
    maximum=max(v['output_record_id'] for v in mapping)
    if maximum>len(mapping) or set(v['output_record_id'] for v in mapping)!=set(range(1,len(mapping)+1)):raise BridgeError('SUBSET_OUTPUT_IDENTITY')
    header=bytearray(original[start:data]);struct.pack_into('<i',header,324,maximum+1)
    records=bytearray(original[data:data+length]+b'\0'*(maximum*length))
    for item in mapping:
        old,new=item['source_record_id'],item['output_record_id']
        if not 1<=old<count:raise BridgeError('SUBSET_ATTRIBUTE_IDENTITY')
        records[new*length:(new+1)*length]=original[data+old*length:data+(old+1)*length]
    restored=bytearray(_replace_sections(current,entries,{index:bytes(header)+bytes(records)}))
    restored[91:260]=original[91:260]
    candidate.write_bytes(restored)


def _wp_subset_mapping(source:Path,candidate:Path,mapping:list[dict],transform=None,*,restore_nodes=False):
    """Match physical arcs by shape and owners; nodes by incident arcs and XY.

    Spatial indexing only finds candidates. There must be exactly one matching
    source identity, so coincident arcs never silently exchange attributes.
    Closed native ring arcs may have no endpoint-node identities (both zero).
    """
    blob, _, sections, arcs = _wp_arc_records(source)
    for aid, record in arcs.items():
        record['owner_sides'] = struct.unpack_from('<2i', blob, sections[3][0] + aid * 24 + 8)
    return _wp_copy_mapping(arcs, candidate, mapping, transform, restore_nodes=restore_nodes)


def _wp_subset_attributes(source:Path,candidate:Path,mapping:list[dict],transform=None,*,restore=False):
    original,reader,sections=read_native(source)
    identities=_wp_subset_mapping(source,candidate,mapping,transform,restore_nodes=restore)
    current,other,entries=read_native(candidate);replacements={};tables={}
    for index,key in [(2,'arc_mapping'),(5,'node_mapping')]:
        offset,size=sections[index]
        if size<348 or original[offset:offset+2]!=b'\x60\x44' or original[offset+320:offset+322]!=b'\x60\x44':
            # The pinned writer also has metadata-only auxiliary blocks here.
            # Their timestamp bytes must not be interpreted as attribute counts.
            tables[key.removesuffix('_mapping')]={'section':index,'source_rows':0,'source_layout':'no native attribute header'}
            continue
        _,start,data,count,width=_table(original,reader,sections,index);pairs=identities[key]
        # A one-row table contains only its reserved slot; it has no per-object attributes.
        pairs=pairs if count>1 else []
        maximum=max((v['output_record_id'] for v in pairs),default=0)
        header=bytearray(original[start:data]);struct.pack_into('<i',header,324,maximum+1)
        records=bytearray(original[data:data+width]+b'\0'*(maximum*width))
        for pair in pairs:
            old,new=pair['source_record_id'],pair['output_record_id']
            if not 1<=old<count:raise BridgeError('SUBSET_AUXILIARY_ATTRIBUTE_IDENTITY')
            records[new*width:(new+1)*width]=original[data+old*width:data+(old+1)*width]
        expected=bytes(header)+bytes(records);offset,size=entries[index]
        if restore:replacements[index]=expected
        elif current[offset:offset+size]!=expected:raise BridgeError('SUBSET_AUXILIARY_ATTRIBUTE_BYTES_CHANGED')
        tables[key.removesuffix('_mapping')]={'section':index,'source_rows':count-1,'output_rows':maximum,'record_width':width}
    if restore:candidate.write_bytes(_replace_sections(current,entries,replacements))
    return {**identities,'tables':tables,'attribute_records_byte_identical':True,
            'identity_basis':'Arc geometry plus selected region owners; node XY plus incident physical arc identities. Ambiguous matches rejected.'}


def subset_transform(parameters):
    if parameters is None:return None
    if not isinstance(parameters,dict) or set(parameters)!={'translation','scale','rotation_degrees','order','coordinate_frame'}:raise BridgeError('SUBSET_TRANSFORM_FIELDS')
    if parameters['coordinate_frame']!='source':raise BridgeError('SUBSET_TRANSFORM_FRAME: source XY coordinate units required')
    for key in ('translation','scale'):
        values=parameters[key]
        if not isinstance(values,list) or len(values)!=2 or any(type(v) not in (int,float) or not math.isfinite(v) for v in values):raise BridgeError('SUBSET_TRANSFORM_NUMBERS: '+key)
    if any(v==0 for v in parameters['scale']):raise BridgeError('SUBSET_TRANSFORM_ZERO_SCALE')
    angle=parameters['rotation_degrees'];order=parameters['order']
    if type(angle) not in (int,float) or not math.isfinite(angle):raise BridgeError('SUBSET_TRANSFORM_ANGLE')
    if not isinstance(order,list) or len(order)!=3 or any(not isinstance(v,str) for v in order) or set(order)!={'scale','rotate','translate'}:raise BridgeError('SUBSET_TRANSFORM_ORDER')
    return {k:list(v) if isinstance(v,list) else v for k,v in parameters.items()}


def _check_subset(source:Path,candidate:Path,mapping:list[dict],transform=None):
    a,b,sa=read_native(source);c,d,sd=read_native(candidate)
    original_ids,actual_ids=native_ids(b),native_ids(d)
    if b.shapeType!=d.shapeType or actual_ids!=[m['output_record_id'] for m in mapping]:raise BridgeError('SUBSET_REOPEN_IDENTITY')
    # The native CopyMapParam contract includes the complete saved parameter
    # block, not just an EPSG name or a guessed local coordinate unit.
    if a[91:260]!=c[91:260]:raise BridgeError('SUBSET_MAP_PARAMETERS_CHANGED')
    _,_,start,_,width=_table(a,b,sa);_,_,other,_,other_width=_table(c,d,sd)
    if width!=other_width or list(b.data.columns)!=list(d.data.columns):raise BridgeError('SUBSET_ATTRIBUTE_SCHEMA_CHANGED')
    rows={rid:i for i,rid in enumerate(original_ids)};output_rows={rid:i for i,rid in enumerate(actual_ids)}
    matrix=_subset_matrix(transform) if transform else None;maximum_error=0.;source_equal=True
    for item in mapping:
        old,new=item['source_record_id'],item['output_record_id'];i,j=rows[old],output_rows[new]
        expected=affine_transform(b.geom[i],matrix) if matrix else b.geom[i]
        source_equal=source_equal and b.geom[i].equals(d.geom[j])
        if matrix:
            # Native shared-arc joins contain repeated vertices. Floating
            # roundoff can change their canonical ring start without changing
            # the shape; remove only adjacent steps within 128 machine ulps.
            tolerance=max(1.,*(abs(v) for v in expected.bounds))*128*math.ulp(1.)
            if not expected.equals(d.geom[j]) and not remove_repeated_points(expected,tolerance).equals_exact(remove_repeated_points(d.geom[j],tolerance),tolerance=tolerance,normalize=True):raise BridgeError('SUBSET_TRANSFORM_GEOMETRY_DIFF')
            maximum_error=max(maximum_error,expected.hausdorff_distance(d.geom[j]))
        elif not expected.equals(d.geom[j]):raise BridgeError('SUBSET_GEOMETRY_CHANGED')
        if a[start+old*width:start+(old+1)*width]!=c[other+new*width:other+(new+1)*width]:raise BridgeError('SUBSET_ATTRIBUTE_BYTES_CHANGED')
        if _diff_dicts(_extract_attributes(b,i),_extract_attributes(d,j)):raise BridgeError('SUBSET_ATTRIBUTES_CHANGED')
        styles=_diff_dicts(_extract_style(b,i),_extract_style(d,j))
        if b.shapeType=='POLYGON':styles={k:v for k,v in styles.items() if k not in {'field5','field6','field7'}}
        if styles:raise BridgeError('SUBSET_GRAPHIC_PARAMETERS_CHANGED')
        if b.shapeType=='POINT' and annotation_text(a,sa,old)!=annotation_text(c,sd,new):raise BridgeError('SUBSET_ANNOTATION_CHANGED')
    subordinate={}
    if b.shapeType=='POLYGON':
        validate_wp_topology(candidate)
        subordinate={'polygon_subordinate_records':_wp_subset_attributes(source,candidate,mapping,transform)}
    return {'count':len(mapping),'mapping':mapping,'geometry_equal':source_equal,'primary_attribute_records_byte_identical':True,
        'annotation_equal':True,'graphic_parameters_equal':True,'map_parameters_byte_identical':True,**subordinate,
        **({'geometry_matches_requested_transform':True,'transform':transform,'source_unit_matrix':matrix,'maximum_geometry_error':maximum_error,
            'coordinate_check':'GEOS topological equality or repeated-step-normalized structural equality within 128 machine ulps times coordinate magnitude'} if matrix else {})}


def invoke_com(root,folder,runtime,operation,source_name,target_name,control_name,label):
    return _invoke_com(root, folder, runtime, operation, source_name, target_name, control_name,
                       label, alias_type=NativePathAlias, run_child=_run_child)


def prepare_native_subset(bridge,file,expected_sha256,record_ids,template,request_id,transform=None,target=None):
    if target is not None:
        if transform is not None:raise BridgeError('APPEND_TRANSFORM: first create an explicitly transformed selection, then append it')
        return prepare_append(bridge, file, expected_sha256, record_ids, template, request_id, target,
                              finish=finish_native_append)
    source=Path(file).resolve(strict=True);blob,reader,sections=read_native(source)
    if sha(blob)!=expected_sha256:raise BridgeError('STALE_SOURCE')
    active=set(native_ids(reader))
    if not isinstance(record_ids,list) or not 1<=len(record_ids)<=200000 or any(type(v) is not int or v not in active for v in record_ids) or len(set(record_ids))!=len(record_ids):
        raise BridgeError('SUBSET_RECORD_IDS: unique active physical IDs required')
    if reader.shapeType=='POLYGON':
        for i,(offset,size) in enumerate(sections):
            if i!=native._ATTR_HEADER_INDEX['POLYGON'] and size>=348 and blob[offset:offset+2]==blob[offset+320:offset+322]==b'\x60\x44':
                fields,count,_=struct.unpack_from('<hih',blob,offset+322)
                if fields>0 and count>1 and i not in {2,5}:raise BridgeError('SUBSET_AUXILIARY_ATTRIBUTES: unknown nonempty attribute section needs an explicit mapping')
                if i in {2,5}:_table(blob,reader,sections,i)
    if not isinstance(template,dict) or set(template)!={'name'} or not isinstance(template['name'],str) or not re.fullmatch(r'[a-z0-9][a-z0-9_.-]{0,55}\.(wt|wl|wp)',template['name']) or Path(template['name']).suffix!=source.suffix.lower():
        raise BridgeError('SUBSET_OUTPUT_NAME: lowercase ASCII filename with the source vector extension')
    transform=subset_transform(transform)
    if transform:_subset_matrix(transform)
    exe,bas=backend_configuration(bridge.root)
    payload={'operation':'native.subset','file':str(source),'expected_sha256':expected_sha256,'record_ids':record_ids,'template':template,'subset_protocol':1}
    if transform:payload|={'transform':transform,'subset_protocol':2}
    if reader.shapeType=='POLYGON':payload['subset_protocol']=3
    stage,receipt,created=begin_bundle(bridge,payload,request_id,[{'file':str(source),'sha256':expected_sha256}],template['name'])
    if not created:return receipt
    try:
        record_producer(stage)
        runtime=stage/'sdk-runtime';private_com_runtime(bas.parent,runtime)
        folder=stage/'native';folder.mkdir();suffix=source.suffix.lower();(folder/('input'+suffix)).write_bytes(blob)
        (folder/'input.json').write_text(json_text({'suffix':suffix}),encoding='utf8')
        control=f'{KINDS[reader.shapeType]} {len(record_ids)}\n'+' '.join(map(str,record_ids))
        if transform:
            _,factor=native._read_crs(io.BytesIO(blob))
            if not math.isfinite(factor) or factor<=0:raise BridgeError('SUBSET_TRANSFORM_COORDINATE_FACTOR')
            dx,dy=transform['translation'];sx,sy=transform['scale'];codes={'translate':1,'rotate':2,'scale':3}
            values=[sx,sy,transform['rotation_degrees'],dx/factor,dy/factor,*[codes[k] for k in transform['order']]]
            control+='\ntransform '+' '.join(repr(v) for v in values)
        (folder/'selection.txt').write_text(control,encoding='ascii')
        execution,events=invoke_com(bridge.root,folder,runtime,'subset','input'+suffix,'copied'+suffix,'selection.txt','native-com.json')
        return finish_native_subset(bridge,request_id,stage,payload,execution,events)
    except Exception as error:fail_bundle(bridge,request_id,error);raise


def finish_native_subset(bridge,request_id,stage,payload,execution,events,recovered=False):
    suffix=Path(payload['file']).suffix.lower();source=stage/'native'/('input'+suffix);copied=stage/'native'/('copied'+suffix)
    if file_sha(source)!=payload['expected_sha256']:raise BridgeError('SUBSET_SOURCE_SNAPSHOT_CHANGED')
    saved=next((e for e in events if e['event']=='com_subset_saved'),None)
    mapping=[{k:v for k,v in e.items() if k!='event'} for e in events if e['event']=='com_entity_mapping']
    if not saved or file_sha(copied)!=saved['sha256'] or [v['source_record_id'] for v in mapping]!=payload['record_ids'] or saved['count']!=len(mapping):raise BridgeError('SUBSET_NATIVE_RECEIPT_DIFF')
    if sum(e['event']=='com_subset_transformed' for e in events)!=(1 if payload.get('transform') else 0):raise BridgeError('SUBSET_TRANSFORM_RECEIPT_DIFF')
    job=stage/('verified-'+uuid.uuid4().hex[:8]);job.mkdir();canonical=job/('input'+suffix);shutil.copyfile(copied,canonical)
    transform=payload.get('transform')
    _restore_primary_attributes(source,canonical,mapping)
    _,reader,_=read_native(canonical)
    if reader.shapeType=='POLYGON':_wp_subset_attributes(source,canonical,mapping,transform,restore=True)
    _check_subset(source,canonical,mapping,transform)
    exe,bas=backend_configuration(bridge.root);result=job/('result'+suffix)
    host=_invoke(exe,bas,job,reader.shapeType,'resave',result,'native-save.json');_validate(canonical,result,'resave',{})
    verification=_check_subset(source,result,mapping,transform)
    fresh=stage/('reopen-'+uuid.uuid4().hex[:8]);fresh.mkdir();shutil.copyfile(result,fresh/('input'+suffix))
    reopened=_invoke(exe,bas,fresh,reader.shapeType,'inspect',log_name='native-reopen.json')
    if reopened['active']!=len(mapping) or reopened['pid']==execution['pid']:raise BridgeError('SUBSET_FRESH_REOPEN_FAILED')
    if file_sha(Path(payload['file']))!=payload['expected_sha256']:raise BridgeError('STALE_SOURCE')
    files=stage/'files';files.mkdir(exist_ok=recovered);target=files/payload['template']['name'];shutil.copyfile(result,target)
    witness={'schema':'mapgis-agent/native-subset/1','native_sha256':file_sha(target),'source_sha256':payload['expected_sha256'],**verification}
    (files/(target.name+'.json')).write_text(json_text(witness),encoding='utf8')
    return finish_bundle(bridge,request_id,files,{'backend':'MapGIS 6.7 installed SDK CopyList plus byte-preserved primary attributes and BAS60 save',
        'native_execution':execution,'native_save':host,'native_reopen':reopened,'source_preserved':True,
        'source_ids_are_physical':True,'verification':verification,'registry_changed':False,'mouse_or_keyboard_input':False,
        'sdk_attribute_reader':'Not used: incompatible on observed extended tables; verified source primary records copied verbatim',
        'polygon_subordinate_records':verification.get('polygon_subordinate_records','Not a WP file'),
        'replayed':False,'reconciled_after_interruption':recovered})


def reconcile_native_subset(bridge,request_id):
    return recover_native(bridge, request_id, finish_native_subset,
                          'no selection copy was replayed')
