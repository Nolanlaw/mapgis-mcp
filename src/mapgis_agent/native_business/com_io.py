"""MapGIS file and child-process adapters for subset and append."""
from __future__ import annotations

from pathlib import Path
import struct

from ..comparison import _diff_dicts
from ..creation import _replace_sections
from ..foundation import BridgeError
from ..native_backend import _run_child, backend_configuration
from ..native_paths import NativePathAlias
from ..snapshot import read_native
from ..topology import _wp_arc_records, _wp_nodes
from .com_common import _subset_matrix, endpoint_map, mapped_owner_sides, match_arcs


def invoke_com(root,folder,runtime,operation,source_name,target_name,control_name,label, *,
               alias_type=None, run_child=None):
    if alias_type is None:
        alias_type = NativePathAlias
    if run_child is None:
        run_child = _run_child
    exe,bas=backend_configuration(Path(root))
    with alias_type(runtime,record_folder=folder) as library,alias_type(folder) as data:
        return run_child([str(exe),'com',str(bas),str(library.path/'private.manifest'),operation,
            str(data.path/source_name),'-' if target_name=='-' else str(data.path/target_name),
            '-' if control_name=='-' else str(data.path/control_name)],folder,label)


def _wp_copy_mapping(old,candidate,mapping,transform=None,*,restore_nodes=False,node_ids=None,node_count=None,include_unowned=False):
    """The same geometry/owner/incidence proof also accepts merged source IDs."""
    blob, _, sections, new = _wp_arc_records(candidate)
    regions={m['source_record_id']:m['output_record_id'] for m in mapping}
    old={i:a for i,a in old.items() if regions.keys() & set(a['owner_region_ids']) or (include_unowned and not a['owner_region_ids'])}
    matrix = _subset_matrix(transform) if transform else None
    arcs = match_arcs(old, new, regions, matrix)
    for pair in arcs:
        if _diff_dicts(old[pair['source_record_id']]['style'], new[pair['output_record_id']]['style']):
            raise BridgeError('SUBSET_ARC_GRAPHIC_PARAMETERS_CHANGED')
    assigned={i:a for i,a in old.items() if a['node_ids']!=[0,0]}
    old_nodes=_wp_nodes(assigned)
    if node_ids is None:node_ids={identity:i for i,identity in enumerate(sorted(old_nodes),1)}
    elif set(node_ids)!=set(old_nodes) or len(set(node_ids.values()))!=len(node_ids) or any(v<1 for v in node_ids.values()):raise BridgeError('SUBSET_NODE_IDENTITY_MAP')
    nodes=[{'source_record_id':old,'output_record_id':new} for old,new in node_ids.items()]
    endpoint_ids = endpoint_map(old, new, arcs, matrix, node_ids)
    reflected = transform is not None and (transform['scale'][0] < 0) != (transform['scale'][1] < 0)
    sides = mapped_owner_sides(old, new, arcs, regions, node_ids, endpoint_ids, reflected)
    if restore_nodes:
        _restore_subset_nodes(candidate, endpoint_ids, len(node_ids) if node_count is None else node_count,
                              reflected=reflected, sides=sides)
    else:
        for aid, owners in sides.items():
            if struct.unpack_from('<2i', blob, sections[3][0] + aid * 24 + 8) != owners:
                raise BridgeError('SUBSET_ARC_OWNER_SIDES_CHANGED')
        if any(new[aid]['node_ids']!=ids for aid,ids in endpoint_ids.items()):raise BridgeError('SUBSET_NODE_IDENTITY_CHANGED')
        # Incidence is checked from the assigned output topology, independently
        # of the source-to-output endpoint assignment above.
        actual_nodes=_wp_nodes({i:a for i,a in new.items() if a['node_ids']!=[0,0]})
        arc_ids={m['source_record_id']:m['output_record_id'] for m in arcs}
        for old_id,new_id in node_ids.items():
            if set(actual_nodes[new_id]['incident_arc_ids'])!={arc_ids[i] for i in old_nodes[old_id]['incident_arc_ids']}:raise BridgeError('SUBSET_NODE_INCIDENCE_CHANGED')
    return {'arc_mapping':arcs,'node_mapping':nodes}


def _reverse_region_walk(coordinates, offset, count, endpoints):
    """Reverse each signed ring separately, retaining vertex count and separators."""
    if count < 2 or offset < 0 or offset + count * 4 > len(coordinates):
        raise BridgeError('SUBSET_REGION_WALK_LAYOUT')
    start = offset + 4
    walk = list(struct.unpack_from(f'<{count - 1}i', coordinates, start))
    first = 0
    for i, arc in enumerate(walk + [0]):
        if arc:
            if abs(arc) not in endpoints:
                raise BridgeError('SUBSET_REGION_WALK_ARC')
            continue
        if i == first:
            raise BridgeError('SUBSET_REGION_WALK_EMPTY')
        walk[first:i] = [-item for item in reversed(walk[first:i])]
        first = i + 1
    struct.pack_into(f'<{len(walk)}i', coordinates, start, *walk)


def _restore_subset_nodes(candidate:Path,endpoints:dict,count:int,*,reflected,sides):
    """Supply the pinned WP node prefix and endpoint IDs omitted by CopyList."""
    blob,reader,sections=read_native(candidate);arc_index=bytearray(blob[sections[0][0]:sum(sections[0])])
    topology=bytearray(blob[sections[3][0]:sum(sections[3])]);coordinates=blob[sections[1][0]:sum(sections[1])]
    regions=bytearray(blob[sections[8][0]:sum(sections[8])])
    if count>65535:raise BridgeError('SUBSET_NODE_TABLE_LIMIT: verified 16-bit node prefix exceeded')
    stored={i:struct.unpack_from('<2i',arc_index,i*57+10) for i in range(1,len(arc_index)//57)}
    if set(endpoints)!={i for i in stored if arc_index[i*57]}:raise BridgeError('SUBSET_NODE_ARC_LAYOUT')
    first=min((offset for count,offset in stored.values() if count),default=2)
    prefix=coordinates[:first]
    if prefix[:2]!=b'\0\0' or len(prefix)%4!=2 or any(struct.unpack_from('<2H',prefix,i)!=(0,(i-2)//4+1) for i in range(2,len(prefix),4)):
        raise BridgeError('SUBSET_NODE_PREFIX_LAYOUT')
    replacement=struct.pack('<H',0)+b''.join(struct.pack('<2H',0,i) for i in range(1,count+1));delta=len(replacement)-first
    # CopyList transforms XY but retains signed walks and can reorder
    # owners by copy order. Keep arc vertices and directional styles intact.
    if reflected:
        coordinates = bytearray(coordinates)
    for aid,ids in endpoints.items():
        struct.pack_into('<2i',topology,aid*24,*ids)
        if aid in sides:
            struct.pack_into('<2i', topology, aid*24+8, *sides[aid])
    for aid,(points,offset) in stored.items():
        if points:
            if offset<first:raise BridgeError('SUBSET_NODE_ARC_OFFSET')
            struct.pack_into('<i',arc_index,aid*57+14,offset+delta)
    for identity in range(1,len(regions)//40):
        size, offset = struct.unpack_from('<2i', regions, identity*40+1)
        if not size:continue
        if offset<first:raise BridgeError('SUBSET_NODE_REGION_WALK_OFFSET')
        if reflected and regions[identity*40]:
            _reverse_region_walk(coordinates, offset, size, endpoints)
        struct.pack_into('<i',regions,identity*40+5,offset+delta)
    candidate.write_bytes(_replace_sections(blob,sections,{0:arc_index,1:replacement+coordinates[first:],3:topology,8:regions}))
