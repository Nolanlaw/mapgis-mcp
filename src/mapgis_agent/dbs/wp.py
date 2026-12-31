"""Encode WP geometry with the pinned writer and retain native parameter bytes."""
from itertools import groupby

import geopandas as gpd
import numpy as np
from pymapgis import Writer, writer
import shapely

from ..creation import _new_region_arc_index
from ..foundation import BridgeError
from ..io.native import _section_entries
from ..topology import _attribute_table


def _independent_rings(geoms):
    """Prove one clockwise arc per feature. Shared vertices require decomposition."""
    if (shapely.get_type_id(geoms) != 3).any() or shapely.get_num_interior_rings(geoms).any():
        return None
    rings = shapely.orient_polygons(geoms, exterior_cw=True)
    counts = shapely.get_num_coordinates(rings)
    xy = shapely.get_coordinates(rings)
    keep = np.ones(len(xy), dtype=bool)
    ends = counts.cumsum()
    keep[ends - 1] = False
    vertices = xy[keep]
    vertices[vertices == 0] = 0  # Canonicalize negative zero before byte comparison.
    if np.unique(vertices.view('V16')).size != len(vertices):
        return None
    if len(geoms) > 65535:
        raise BridgeError('NATIVE_NODE_LIMIT_EXCEEDED: split the window into smaller sheets')
    arcs = [xy[start:end].tolist() for start, end in zip(ends-counts, ends)]
    owners = [(i, 0) for i in range(1, len(arcs)+1)]
    nodes = {(round(a[0][0], 12), round(a[0][1], 12)): i for i, a in enumerate(arcs, 1)}
    return (arcs, owners, nodes) if len(nodes) == len(arcs) else None


def _params(selected):
    """Only offsets 1..8 of each 40-byte region record refer to the old walk."""
    params = bytearray(40 * (len(selected) + 1))
    params[0] = 4
    for _, group in groupby(selected, key=lambda item: id(item[1])):
        layer = next(group)[1]
        for auxiliary in (2, 5):
            table = _attribute_table(layer.blob, layer.sections, auxiliary)
            if table is not None and table['fields']:
                raise BridgeError('DBS_TOPOLOGY: an arc/node attribute dictionary requires explicit remapping')
    for i, (_, layer, row, _) in enumerate(selected, 1):
        pos = layer.sections[8][0] + layer.ids[row]*40
        params[i*40:(i+1)*40] = layer.blob[pos:pos+40]
    return params


def _independent_walks(coords, params, arcs):
    # The pinned native layout is [vertex count + 1, positive arc ID].
    # Arc starts are already unique and clockwise, including after clipping.
    count = len(arcs)
    offsets = np.ndarray((count, 2), '<i4', buffer=params, offset=41, strides=(40, 4))
    offsets[:, 0] = 2
    offsets[:, 1] = len(coords) + 8 * np.arange(count)
    walks = np.empty((count, 2), dtype='<i4')
    walks[:, 0] = np.fromiter(map(len, arcs), dtype=np.int32, count=count) + 1
    walks[:, 1] = np.arange(1, count + 1)
    return coords + walks.tobytes()


def encode_wp(selected, geoms, attributes, crs, scale):
    """Use the same topology, metadata and header codecs as native creation.

    Attribute and style rows are already encoded. Avoid building a second
    GeoJSON collection and a throwaway database just to replace those rows.
    """
    frame = gpd.GeoDataFrame(geometry=geoms, crs=crs)
    encoder = Writer(frame, make_valid=False, map_scale=scale, snap_tolerance=0)
    factor = encoder._scale_factor()
    simple = _independent_rings(geoms)
    try:
        index, coords, topo, _, arcs, layers, _ = writer._encode_polygons(
            frame, None, factor, False, 0., prepared_topology=simple)
    except ValueError as exc:
        raise BridgeError(str(exc)) from exc
    params = _params(selected)
    if simple:
        coords = _independent_walks(coords, params, arcs)
    meta3, aux5, meta6, boxes, flags = writer._encode_polygon_aux(arcs, factor, layers)
    sections = {0: index, 1: coords, 2: meta3, 3: topo, 4: aux5, 5: meta6, 6: boxes, 7: flags,
                8: params, 9: attributes, 10: writer._encode_polygon_label_boxes(frame, factor),
                12: writer._encode_polygon_footer(frame)}
    fields = {**writer._crs_header_fields(crs, scale),
              **writer._header_crs_block_fields(crs, scale, frame.total_bounds),
              **encoder._header_extent_fields(sections)}
    if crs is None:  # Unscaled native drawing with a hash-bound projected sidecar.
        fields.update({91: ('H', 0), 109: ('H', 0), 143: ('d', 0.)})
    raw = writer._assemble_file('POLYGON', fields, sections)
    if not simple:
        raw = _new_region_arc_index(raw, _section_entries(raw), geoms, factor)
    return raw
