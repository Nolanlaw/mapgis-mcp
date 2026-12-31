"""Planar vector operators with explicit source records and QA output."""
from __future__ import annotations

from dataclasses import dataclass
import math

import numpy as np
from pyproj.transformer import TransformerGroup
import shapely
from shapely import get_parts, polygonize_full, unary_union, STRtree, line_merge
from shapely.geometry import mapping, shape
from shapely.ops import split, substring
from shapely.affinity import affine_transform

from .foundation import BridgeError, json_text
from .io.crs_sidecar import explicit_crs




_PROJECT_2D_ERROR = "NATIVE_2D_REQUIRED: explicit Z/M handling is required before 2D CRS transformation"


@dataclass(frozen=True)
class _Context:
    operation_id: str
    source: list[dict]
    geometries: list | np.ndarray
    parameters: dict
    qa: dict
    crs: object


def _replace(context):
    source = context.source
    geometries = context.geometries
    parameters = context.parameters
    qa = context.qa
    updates = parameters.get('updates')
    if not isinstance(updates, list) or not updates or not all(isinstance(u, dict) for u in updates):
        raise BridgeError('EDIT_UPDATES_REQUIRED')
    by_id = {f['id']: i for i, f in enumerate(source)}
    edited = []
    for update in updates:
        key = update.get('feature_id')
        if not isinstance(key, str) or key not in by_id:
            raise BridgeError('EDIT_UNKNOWN_FEATURE')
        if key in edited:
            raise BridgeError('EDIT_DUPLICATE_FEATURE')
        original = geometries[by_id[key]]
        try:
            replacement = shape(update['geometry'])
            family = lambda g: g.geom_type.removeprefix('Multi')
            if (replacement.is_empty or not replacement.is_valid or replacement.has_z
                    or getattr(replacement, 'has_m', False) or family(replacement) != family(original)
                    or not all(math.isfinite(n) for n in replacement.bounds)):
                raise ValueError('invalid 2D geometry or changed native family')
        except (KeyError, TypeError, ValueError) as exc:
            raise BridgeError('EDIT_INVALID_GEOMETRY') from exc
        source[by_id[key]]['geometry'] = mapping(replacement)
        edited.append(key)
    qa.update(edited_feature_ids=edited, attribute_policy='original attributes, text and style retained; other selected geometry unchanged')
    return source


def _split(context):
    operation_id = context.operation_id
    source = context.source
    geometries = context.geometries
    parameters = context.parameters
    qa = context.qa
    required_type = 'LineString' if operation_id == 'line.split' else 'Polygon'
    if any(g.geom_type not in {required_type, 'Multi' + required_type} for g in geometries):
        raise BridgeError('SPLIT_GEOMETRY_TYPE')
    try:
        cutter = shape(parameters['splitter'])
        allowed = {'Point', 'MultiPoint', 'LineString', 'MultiLineString'} if required_type == 'LineString' else {'LineString'}
        if cutter.is_empty or not cutter.is_valid or cutter.has_z or cutter.geom_type not in allowed:
            raise ValueError('unsupported splitter')
        parts = [list(split(g, cutter).geoms) for g in geometries]
    except (KeyError, TypeError, ValueError) as exc:
        raise BridgeError('SPLIT_INVALID_SPLITTER: no implicit snap or overlapping linework') from exc
    if not any(len(items) > 1 for items in parts):
        raise BridgeError('SPLIT_DID_NOT_CUT: splitter must intersect exactly; snap explicitly first')
    source = [{**f, 'id': f['id'] + ':split-' + str(i), 'geometry': mapping(g)}
              for f, items in zip(source, parts) for i, g in enumerate(items, 1)]
    qa.update(split_parts=[len(items) for items in parts], snapping_applied=False,
              attribute_policy='each result retains its source attributes, text and style')
    return source


def _merge_lines(context):
    source = context.source
    geometries = context.geometries
    parameters = context.parameters
    qa = context.qa
    if len(source) < 2 or any(g.geom_type != 'LineString' for g in geometries):
        raise BridgeError('MERGE_LINES_REQUIRED')
    directed = parameters.get('directed', True)
    if type(directed) is not bool:
        raise BridgeError('MERGE_DIRECTION_REQUIRED')
    selected = parameters.get('attribute_source_id')
    if selected is None:
        metadata = [json_text({k: f.get(k) for k in ('properties', 'style', 'text')}) for f in source]
        if len(set(metadata)) != 1:
            raise BridgeError('MERGE_METADATA_CONFLICT: choose attribute_source_id explicitly')
        chosen = source[0]
    else:
        chosen = next((f for f in source if f['id'] == selected), None)
        if chosen is None:
            raise BridgeError('EDIT_UNKNOWN_FEATURE')
    merged = line_merge(shapely.multilinestrings(geometries), directed=directed)
    if merged.is_empty or merged.geom_type != 'LineString':
        raise BridgeError('MERGE_NOT_CONTIGUOUS: endpoints and direction must agree; no implicit snap')
    qa.update(merged_source_ids=[f['id'] for f in source], attribute_source_id=chosen['id'], directed=directed,
              attribute_policy='all metadata from the explicitly selected source, or identical input metadata')
    source = [{**chosen, 'id': 'merge:' + chosen['id'], 'geometry': mapping(merged)}]
    return source


def _transform_lines(context):
    operation_id = context.operation_id
    source = context.source
    geometries = context.geometries
    parameters = context.parameters
    qa = context.qa
    if operation_id != 'geometry.densify' and any(g.geom_type != 'LineString' for g in geometries):
        raise BridgeError('EDIT_LINES_REQUIRED')
    def number(name):
        value = parameters.get(name)
        if type(value) not in (float, int) or not math.isfinite(value):
            raise BridgeError('EDIT_FINITE_PARAMETER: ' + name)
        return value
    if operation_id == 'line.reverse':
        transformed = shapely.reverse(geometries)
    elif operation_id == 'line.offset':
        distance = number('distance')
        segments = parameters.get('quad_segs', 8)
        join = parameters.get('join_style', 'round')
        mitre = parameters.get('mitre_limit', 5.0)
        if (distance == 0 or type(segments) is not int or not 4 <= segments <= 128
                or join not in {'round', 'bevel', 'mitre'} or type(mitre) not in (int, float)
                or not math.isfinite(mitre) or mitre <= 0):
            raise BridgeError('OFFSET_PARAMETERS')
        transformed = shapely.offset_curve(geometries, distance, quad_segs=segments,
                                           join_style=join, mitre_limit=mitre)
        qa.update(distance=distance, side='left' if distance > 0 else 'right', quad_segs=segments, join_style=join, mitre_limit=mitre)
    elif operation_id == 'line.substring':
        start, end = number('start'), number('end')
        normalized = parameters.get('normalized', False)
        if type(normalized) is not bool or not 0 <= start < end or any(end > (1 if normalized else g.length) for g in geometries):
            raise BridgeError('SUBSTRING_RANGE: 0 <= start < end <= length or normalized 1; no clamping')
        transformed = [substring(g, start, end, normalized=normalized) for g in geometries]
        qa.update(start=start, end=end, normalized=normalized)
    else:
        maximum = number('max_segment_length')
        if maximum <= 0:
            raise BridgeError('DENSIFY_POSITIVE_LENGTH')
        transformed = shapely.segmentize(geometries, maximum)
        qa['max_segment_length'] = maximum
    if shapely.is_empty(transformed).any() or not shapely.is_valid(transformed).all():
        raise BridgeError('EDIT_COLLAPSED_GEOMETRY')
    source = [{**f, 'geometry': mapping(g)} for f, g in zip(source, transformed)]
    qa['attribute_policy'] = 'original source attributes, text and style retained'
    return source


def _sample_distances(segments, sources):
    """Maximum directed distance per pair, including every edge midpoint."""
    xy, row = shapely.get_coordinates(segments, return_index=True)
    edge = row[:-1] == row[1:]
    midpoints = (xy[:-1][edge] + xy[1:][edge]) * 0.5
    samples = shapely.points(np.concatenate((xy, midpoints)))
    owners = np.concatenate((row, row[:-1][edge]))
    distances = np.zeros(len(segments))
    np.maximum.at(distances, owners, shapely.distance(samples, sources[owners]))
    return distances


def _overlaps_along(segment, source, tol):
    # Subtract the false easting before constructing a narrow buffer or projecting
    # an endpoint. Rounding either foot in map coordinates can erase a short edge.
    origin = shapely.get_coordinates(segment)[0]
    segment, source = shapely.transform([segment, source], lambda xy: xy - origin)
    minimum = 0.9 * segment.length
    if segment.intersection(source.buffer(tol, cap_style='flat')).length < minimum:
        return False
    # A perpendicular crossing can fill the buffer, but its projection has no span.
    xy = shapely.get_coordinates(segment)
    feet = shapely.get_coordinates(shapely.shortest_line(shapely.points(xy), source))[1::2]
    return np.hypot(*np.diff(feet, axis=0).T).sum() >= minimum


def _check_noded_lengths(lengths, owners, sources, tol):
    # Self-overlap counts once within a record, but once per owner across records.
    expected = shapely.length(unary_union(sources[:, None], axis=1))
    attributed = [[] for _ in sources]
    for length, matches in zip(lengths, owners):
        for index in matches:
            attributed[index].append(length)
    actual = [math.fsum(row) for row in attributed]
    for total, target, row in zip(actual, expected, attributed):
        limit = max(1e-9, tol * (len(row) + 4))
        if (target > 0 and not row) or not math.isclose(total, target, rel_tol=0, abs_tol=limit):
            raise BridgeError('NODE_PROVENANCE_LOST')
    count = sum(map(len, attributed))
    if not math.isclose(math.fsum(actual), math.fsum(expected), rel_tol=0, abs_tol=max(1e-9, tol * (count + 4))):
        raise BridgeError('NODE_PROVENANCE_LOST')


def _shared_owners(segment, sources, candidates, primary, tol):
    """Keep genuine shared edges, excluding close parallel or crossing records."""
    owners = []
    for index in candidates:
        if index == primary:
            owners.append(index)
            continue
        shared = sources[primary].intersection(sources[index])
        if shared.length > 0 and _sample_distances([segment], np.array([shared]))[0] <= tol:
            owners.append(index)
    return owners


def _recover_owners(segment, tree, coord_scale, tol):
    # The search may be wide. The overlap test still uses a roundoff-sized strip.
    radius = max(tol * 16, 1e-8 * coord_scale)
    nearby = tree.query(segment, predicate='dwithin', distance=radius)
    sources = tree.geometries
    errors = _sample_distances([segment] * len(nearby), sources[nearby])
    aligned = [int(nearby[j]) for j in np.argsort(errors, kind='stable')
               if errors[j] <= radius and _overlaps_along(segment, sources[nearby[j]], tol * 16)]
    if not aligned:
        raise BridgeError('NODE_PROVENANCE_LOST')
    return _shared_owners(segment, sources, aligned, aligned[0], tol * 16)


def _attribute_noded_segments(segments, source_geoms):
    """Return all source indices per noded edge without snapping any coordinates."""
    segments = np.asarray(segments, dtype=object)
    sources = np.asarray(source_geoms, dtype=object)
    lengths = shapely.length(segments)
    coord_scale = float(np.max(np.abs(shapely.bounds(sources)), initial=1.0))
    tol = max(1e-12, 64.0 * math.ulp(coord_scale))
    tree = STRtree(sources)
    edge, record = tree.query(segments, predicate='dwithin', distance=tol)
    exact = shapely.covered_by(segments[edge], sources[record])
    distances = np.zeros(len(edge))
    if not exact.all():
        distances[~exact] = _sample_distances(segments[edge[~exact]], sources[record[~exact]])
    accepted = exact | (distances <= tol)
    accepted &= lengths[edge] > 0
    for pos in np.flatnonzero(accepted & ~exact & (lengths[edge] <= 4 * tol)):
        accepted[pos] = _overlaps_along(segments[edge[pos]], sources[record[pos]], tol)

    matches = [[] for _ in segments]
    for i, pos in zip(edge[accepted].tolist(), np.flatnonzero(accepted).tolist()):
        matches[i].append(pos)
    owners = []
    for i, positions in enumerate(matches):
        if not positions and lengths[i] > 0:
            owners.append(_recover_owners(segments[i], tree, coord_scale, tol))
            continue
        indices = [int(record[p]) for p in positions]
        if len(indices) > 1 and not exact[positions].all():
            # Rounded crossings on an overlap can fail covered_by for both owners.
            best = min(positions, key=lambda p: (not exact[p], distances[p]))
            indices = _shared_owners(segments[i], sources, indices, record[best], tol)
        owners.append(indices)
    _check_noded_lengths(lengths, owners, sources, tol)
    return owners


def _noded_features(segments, owners, records):
    output = []
    for segment, indices in zip(segments, owners):
        if not indices:
            continue
        geometry = mapping(segment)
        for index in indices:
            original = records[index]
            output.append({**original, 'id': str(len(output) + 1) + ':' + original['id'],
                           'geometry': geometry})
    return output


def _trim_dangles(context):
    source = context.source
    geometries = context.geometries
    parameters = context.parameters
    qa = context.qa
    maximum = parameters.get('max_length')
    if (set(parameters) != {'max_length'} or type(maximum) not in (int, float)
            or not math.isfinite(maximum) or maximum <= 0):
        raise BridgeError('TRIM_LENGTH: explicit positive maximum in source coordinate units required')
    roles = [f.get('properties', {}).get('role') for f in source]
    if any(role not in {'boundary', 'fault', 'contour', 'annotation', 'protected', 'dyke'} for role in roles):
        raise BridgeError('EXPLICIT_LINE_ROLE_REQUIRED')
    indexes = [i for i, role in enumerate(roles) if role == 'boundary']
    if not indexes or any(g.geom_type not in {'LineString', 'MultiLineString'} for g in geometries):
        raise BridgeError('TRIM_LINES_REQUIRED')
    boundaries = [geometries[i] for i in indexes]
    noded = unary_union(boundaries)
    segments = get_parts(noded)
    owners = _attribute_noded_segments(segments, boundaries)
    branches = get_parts(line_merge(noded))
    degree = {}
    for branch in branches:
        for p in (branch.coords[0], branch.coords[-1]):
            degree[p] = degree.get(p, 0) + 1
    removed = {i for i, g in enumerate(branches) if g.length <= maximum
               and (degree[g.coords[0]] == 1 or degree[g.coords[-1]] == 1)}
    if removed:
        # Check the complete partition before intentionally dropping leaf branches.
        membership = _attribute_noded_segments(segments, branches)
        for i, branch_ids in enumerate(membership):
            if all(j in removed for j in branch_ids):
                owners[i] = []
    output = _noded_features(segments, owners, [source[i] for i in indexes])
    output.extend(f for f, role in zip(source, roles) if role != 'boundary')
    qa.update(noded=True, trimmed_branches=len(removed), trimmed_length=sum(branches[i].length for i in sorted(removed)),
        max_length=maximum, trim_policy='one pass over complete degree-2-merged leaf branches; no recursive erosion or snapping',
        preserved_nonboundary_ids=[f['id'] for f, role in zip(source, roles) if role != 'boundary'],
        attribute_policy='each retained noded segment keeps every covering source record; protected roles remain unchanged')
    return output


def _node(context):
    geometries = context.geometries
    if any(g.geom_type not in {'LineString', 'MultiLineString'} for g in geometries):
        raise BridgeError('NODE_LINES_REQUIRED')
    segments = get_parts(unary_union(geometries))
    owners = _attribute_noded_segments(segments, geometries)
    context.qa.update(noded=True, attribute_policy='each segment retains every covering source record; overlaps retain distinct provenance')
    return _noded_features(segments, owners, context.source)


def _snap_grid(context):
    source = context.source
    geometries = context.geometries
    parameters = context.parameters
    qa = context.qa
    crs = context.crs
    grid=parameters.get('grid_size')
    if type(grid) not in (int,float) or not math.isfinite(grid) or grid<=0:raise BridgeError('SNAP_GRID_SIZE')
    if crs and crs.is_geographic:raise BridgeError('PROJECTED_UNITS_REQUIRED')
    snapped = shapely.set_precision(geometries, grid_size=grid, mode='valid_output')
    if (shapely.is_empty(snapped).any() or not shapely.is_valid(snapped).all()
            or not np.array_equal(shapely.get_type_id(snapped), shapely.get_type_id(geometries))):
        raise BridgeError('SNAP_GRID_COLLAPSED_GEOMETRY')
    qa.update(grid_size=grid,max_hausdorff_distance=float(np.max(shapely.hausdorff_distance(geometries, snapped))),
        precision_policy='explicit zero-origin shared lattice in declared source units')
    source=[{**f,'geometry':mapping(g)} for f,g in zip(source,snapped)]
    return source


def _affine(context):
    source = context.source
    geometries = context.geometries
    parameters = context.parameters
    qa = context.qa
    matrix=parameters.get('matrix')
    if (not isinstance(matrix,list) or len(matrix)!=6 or any(type(v) not in (int,float) or not math.isfinite(v) for v in matrix)
            or abs(matrix[0]*matrix[3]-matrix[1]*matrix[2])<1e-15):raise BridgeError('AFFINE_MATRIX: nonsingular [a,b,d,e,xoff,yoff] required')
    source=[{**f,'geometry':mapping(affine_transform(g,matrix))} for f,g in zip(source,geometries)]
    qa.update(affine_matrix=matrix,coordinate_policy='explicit planar affine in declared input/output frame; no earth datum inferred')
    return source


def _polygonize(context):
    source = context.source
    geometries = context.geometries
    qa = context.qa
    roles = [f.get("properties",{}).get("role") for f in source]
    if any(role not in {"boundary","fault","contour","annotation","protected","dyke"} for role in roles):
        raise BridgeError("EXPLICIT_LINE_ROLE_REQUIRED")
    boundaries = [g for g,role in zip(geometries,roles) if role == "boundary"]
    if not boundaries or any(g.geom_type not in {"LineString","MultiLineString"} for g in boundaries):
        raise BridgeError("Polygonize requires boundary linework")
    noded = unary_union(boundaries)
    polygons, cuts, dangles, invalid = polygonize_full(get_parts(noded))
    qa.update({"cuts":len(cuts.geoms),"dangles":len(dangles.geoms),"invalid_rings":len(invalid.geoms),
               "preserved_nonboundary_ids":[f["id"] for f,role in zip(source,roles) if role != "boundary"],
               "excluded_features":[f for f,role in zip(source,roles) if role != "boundary"],
               "node_snapping_applied":False,"input_lines_deleted":False})
    if invalid.geoms or not polygons.geoms:
        raise BridgeError("TOPOLOGY_INVALID: no valid closed areas; inspect linework")
    source = [{"type":"Feature","id":f"area-{index}","geometry":mapping(g),
               "properties":{"ID":index}} for index,g in enumerate(polygons.geoms,1)]
    return source


def _overlay(context):
    operation_id = context.operation_id
    source = context.source
    geometries = context.geometries
    parameters = context.parameters
    qa = context.qa
    mask = shape(parameters["mask"])
    if mask.is_empty or not mask.is_valid:
        raise BridgeError("INVALID_MASK")
    results = (shapely.intersection(geometries, mask) if operation_id == "overlay.clip"
               else shapely.difference(geometries, mask))
    output=[];contacts=[]
    def same_family(result,family):
        if result.is_empty:return []
        if result.geom_type==family:return [result]
        if hasattr(result,'geoms'):return [part for g in result.geoms for part in same_family(g,family)]
        return []
    for f, g, result in zip(source, geometries, results):
        if not result.is_empty:
            parts=same_family(result,g.geom_type.removeprefix('Multi'))
            if parts:output.append({**f,"geometry":mapping(unary_union(parts))})
            else:contacts.append(f['id'])
    source=output
    qa.update({"mask_crs":"same explicitly declared input CRS", "attributes_preserved":True,
        "lower_dimension_contacts":contacts,"dimension_policy":"retain input geometry family; boundary-only lower-dimensional contacts omitted"})
    return source


def _buffer(context):
    source = context.source
    geometries = context.geometries
    parameters = context.parameters
    qa = context.qa
    distance = parameters.get("distance")
    if isinstance(distance,bool) or not isinstance(distance,(float,int)) or not math.isfinite(distance) or distance<=0:
        raise BridgeError("BUFFER_DISTANCE: finite positive map units required")
    segments = parameters.get("quad_segs",16)
    if type(segments) is not int or not 4 <= segments <= 128:
        raise BridgeError("quad_segs must be 4..128")
    buffered = shapely.buffer(geometries, distance, quad_segs=segments)
    source = [{**f, "geometry": mapping(g)} for f, g in zip(source, buffered)]
    qa.update({"distance":distance,"quad_segs":segments,"analytic_area_tolerance":"polygonal arc approximation"})
    return source


def _min_area_retention(before, after):
    # Both topology-preserving simplifiers keep component order. Compare each
    # face separately so a large polygon cannot hide loss of a thin neighbour.
    if (shapely.get_type_id(before) == shapely.GeometryType.MULTIPOLYGON).any():
        before, source_ids = shapely.get_parts(before, return_index=True)
        after, output_ids = shapely.get_parts(after, return_index=True)
        if not np.array_equal(source_ids, output_ids):
            return 0.0
    areas = shapely.area(before)
    faces = areas > 0
    return float(np.min(shapely.area(after[faces]) / areas[faces])) if faces.any() else None


def _simplification_quality(before, after, parameters, qa):
    displacement = float(np.max(shapely.hausdorff_distance(before, after)))
    retention = _min_area_retention(before, after)
    qa.update(max_hausdorff_distance=displacement, max_hausdorff_displacement=displacement,
              min_area_retention_ratio=retention)
    for key in ("max_displacement", "min_area_ratio"):
        if key not in parameters:
            continue
        limit = parameters[key]
        if type(limit) not in (int, float) or not math.isfinite(limit) or limit < 0:
            raise BridgeError(f"SIMPLIFY_LIMIT: {key} must be finite and non-negative")
        if key == "max_displacement" and displacement > limit:
            raise BridgeError(f"SIMPLIFY_DISPLACEMENT: {displacement} exceeds max_displacement={limit}")
        if key == "min_area_ratio":
            if retention is None or limit > 1:
                raise BridgeError("SIMPLIFY_LIMIT: min_area_ratio requires polygons and a ratio in [0, 1]")
            if retention < limit:
                raise BridgeError(f"SIMPLIFY_AREA_LOSS: {retention} below min_area_ratio={limit}")


def _simplify(context):
    source = context.source
    geometries = context.geometries
    parameters = context.parameters
    qa = context.qa
    tolerance=parameters.get("tolerance")
    if isinstance(tolerance,bool) or not isinstance(tolerance,(int,float)) or not math.isfinite(tolerance) or tolerance<=0:
        raise BridgeError("Finite positive tolerance required")
    polygonal = np.isin(shapely.get_type_id(geometries),
                        [shapely.GeometryType.POLYGON, shapely.GeometryType.MULTIPOLYGON]).all()
    # GEOS ignores non-polygonal inputs, including a single GeometryCollection.
    coverage = bool(polygonal and len(geometries) >= 2 and shapely.coverage_is_valid(geometries))
    if coverage:
        try:
            simplified = shapely.coverage_simplify(geometries, tolerance, simplify_boundary=True)
        except shapely.errors.GEOSException as exc:
            raise BridgeError("SIMPLIFICATION_COLLAPSED_GEOMETRY") from exc
    else:
        simplified = shapely.simplify(geometries, tolerance, preserve_topology=True)
    if (len(simplified) != len(geometries) or shapely.is_empty(simplified).any()
            or not shapely.is_valid(simplified).all()
            or (coverage and ((shapely.get_dimensions(simplified) != 2).any()
                              or not shapely.coverage_is_valid(simplified)))):
        raise BridgeError("SIMPLIFICATION_COLLAPSED_GEOMETRY")
    if polygonal:
        qa["coverage_preserved"] = coverage
    if coverage:
        qa["algorithm"] = "geos_coverage_simplify"
    _simplification_quality(geometries, simplified, parameters, qa)
    source=[{**f,"geometry":mapping(g)} for f,g in zip(source,simplified)]
    return source


_AREA_KEYS = {"面积", "AREA", "MPAREA", "SHAPE_AREA"}
_LENGTH_KEYS = {"周长", "长度", "PERIMETER", "MPPERIMETER", "SHAPE_LEN", "LENGTH", "MPLENGTH"}
_MEASURES = _AREA_KEYS | _LENGTH_KEYS


def refresh_measures(feature):
    """Compute fields on the final native record, including each exploded line."""
    properties = feature.get("properties")
    if not isinstance(properties, dict):
        return
    keys = [key for key in properties if isinstance(key, str) and key.upper() in _MEASURES]
    if not keys:
        return
    geometry = shape(feature["geometry"])
    polygon = geometry.geom_type in {"Polygon", "MultiPolygon"}
    if not polygon and geometry.geom_type not in {"LineString", "MultiLineString"}:
        return
    updated = properties.copy()
    for key in keys:
        if key.upper() in _AREA_KEYS and not polygon:
            continue
        value = float(geometry.area if key.upper() in _AREA_KEYS else geometry.length)
        # Never truncate fractional measures to fit an integral input field.
        updated[key] = int(value) if type(properties[key]) is int and value.is_integer() else value
    feature["properties"] = updated


def _dissolve(context):
    source = context.source
    geometries = context.geometries
    parameters = context.parameters
    qa = context.qa
    crs = context.crs
    field=parameters.get("field")
    if 'grid_size' in parameters:
        grid=parameters['grid_size']
        if type(grid) not in (int,float) or not math.isfinite(grid) or grid<=0:raise BridgeError('SNAP_GRID_SIZE')
        if crs and crs.is_geographic:raise BridgeError('PROJECTED_UNITS_REQUIRED')
        snapped = shapely.set_precision(geometries, grid_size=grid, mode='valid_output')
        if shapely.is_empty(snapped).any() or not shapely.is_valid(snapped).all():
            raise BridgeError('SNAP_GRID_COLLAPSED_GEOMETRY')
        qa.update(grid_size=grid, max_hausdorff_distance=float(np.max(shapely.hausdorff_distance(geometries, snapped))))
        geometries=snapped
    groups={}
    for f,g in zip(source,geometries):
        if field not in f.get("properties",{}):
            raise BridgeError("DISSOLVE_FIELD_MISSING")
        key=json_text(f["properties"][field])
        groups.setdefault(key,[]).append((f,g))
    source=[{"type":"Feature","id":f"dissolve-{index}",
             "geometry":mapping(unary_union([g for _,g in group])),
             "properties":{k: v for k, v in group[0][0]["properties"].items()
                           if k == field or k.upper() in _MEASURES},
             } for index,group in enumerate(groups.values(),1)]
    qa["attribute_policy"]="group field retained; derived measures recomputed; other attributes require an explicit aggregation and are omitted"
    return source


def _project(context):
    source = context.source
    geometries = context.geometries
    parameters = context.parameters
    qa = context.qa
    crs = context.crs
    if shapely.has_z(geometries).any() or shapely.has_m(geometries).any():
        raise BridgeError(_PROJECT_2D_ERROR)
    if shapely.is_empty(geometries).any():
        raise BridgeError("INVALID_GEOMETRY: repair explicitly before operation")
    original = explicit_crs(parameters.get("source_crs",{}))
    if original is None or crs is None:
        raise BridgeError("EARTH_CRS_REQUIRED: a local frame has no known datum or earth projection")
    group = TransformerGroup(original,crs,always_xy=True,allow_ballpark=False)
    if not group.transformers or not group.best_available:
        raise BridgeError("PRECISE_TRANSFORM_UNAVAILABLE: missing grids or only ballpark operation; source unchanged")
    transformer=group.transformers[0]
    same_datum = original.geodetic_crs.equals(crs.geodetic_crs,ignore_axis_order=True)
    if transformer.accuracy<0 and not same_datum and not parameters.get("allow_unknown_accuracy",False):
        raise BridgeError("TRANSFORM_ACCURACY_UNKNOWN: explicit tolerance decision required")

    def project_xy(coords):
        if not np.isfinite(coords).all():
            raise BridgeError("INVALID_GEOMETRY: non-finite coordinates")
        xy = np.column_stack(transformer.transform(coords[:, 0], coords[:, 1], errcheck=True))
        if not np.isfinite(xy).all():
            raise BridgeError("INVALID_GEOMETRY: non-finite coordinates")
        return xy

    projected = shapely.transform(geometries, project_xy)
    source = [{**f, "geometry": mapping(g)} for f, g in zip(source, projected)]
    qa.update({"coordinates_transformed":True,"always_xy":True,"transform_description":transformer.description,
               "transform_accuracy_m":transformer.accuracy,"same_geodetic_crs":same_datum,
               "source_crs":original.to_wkt(),"ballpark":False})
    return source


def _classify(context):
    source = context.source
    parameters = context.parameters
    qa = context.qa
    field=parameters.get("field")
    styles=parameters.get("mapping",{})
    missing=sorted({str(f.get("properties",{}).get(field)) for f in source
                    if str(f.get("properties",{}).get(field)) not in styles})
    if missing:
        raise BridgeError("UNMAPPED_CLASSES: " + ",".join(missing))
    source=[{**f,"style":{**f.get("style",{}),**styles[str(f["properties"][field])]}} for f in source]
    qa.update({"classified_count":len(source),"geometry_unchanged":True})
    return source


_OPERATORS = {
    'geometry.replace': _replace,
    'line.split': _split,
    'polygon.split': _split,
    'line.merge': _merge_lines,
    'line.reverse': _transform_lines,
    'line.offset': _transform_lines,
    'line.substring': _transform_lines,
    'geometry.densify': _transform_lines,
    'topology.trim_dangles': _trim_dangles,
    'topology.node': _node,
    'topology.snap_grid': _snap_grid,
    'correction.affine': _affine,
    'topology.polygonize': _polygonize,
    'overlay.clip': _overlay,
    'overlay.difference': _overlay,
    'geometry.buffer': _buffer,
    'geometry.simplify': _simplify,
    'geometry.dissolve': _dissolve,
    'projection.transform': _project,
    'style.classify': _classify,
}


def apply_operator(operation_id, source, geometries, parameters, qa, crs):
    context = _Context(operation_id, source, geometries, parameters, qa, crs)
    return _OPERATORS[operation_id](context)
