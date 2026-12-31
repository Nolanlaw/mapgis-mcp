"""Phase 4 domain regressions on saved MapGIS vectors and the actual operator graph."""
import ast
from importlib.util import resolve_name
import json
from pathlib import Path

import networkx as nx
import pytest
from openpyxl import Workbook
from pymapgis import Reader
from shapely.geometry import LineString, MultiPolygon, Point, Polygon, box, mapping, shape

from mapgis_agent import geology_section
from mapgis_agent.cartography import prepare_map_frame
from mapgis_agent.control_transform import fit_control_transform
from mapgis_agent.core import Bridge
from mapgis_agent.creation import prepare_creation, prepare_modern_crs_creation
from mapgis_agent.drilling.linework import chart_linework
from mapgis_agent.features import prepare_file_operation
from mapgis_agent.foundation import BridgeError, file_sha256
from mapgis_agent.io.crs_sidecar import read_crs_sidecar, resolve_effective_crs
from mapgis_agent.map_sheets import map_sheets
from mapgis_agent.vector import prepare_vector_operation


ROOT = Path(__file__).resolve().parents[1] / 'src' / 'mapgis_agent'
LOCAL = {'kind': 'local', 'name': 'Synthetic section', 'unit': 'metre', 'axis_order': 'xy',
         'reference_sha256': 'a' * 64}
GEO = {'definition': 'EPSG:4490', 'axis_order': 'xy'}
PROJECTED = {'definition': 'EPSG:4549', 'axis_order': 'xy', 'crs_delivery_mode': 'dual_sidecar'}
FRAME = {'kind': 'cartesian', 'unit': 'metre', 'axis_order': 'xyz'}
BAND = box(0, 0, 2000, 8)
ISLAND = [(20, 20), (20, 70), (45, 70), (45, 55), (72, 55), (72, 20), (20, 20)]
ROCK = Polygon(box(0, 0, 120, 100).exterior, [ISLAND, box(82, 30, 99, 49).exterior])


def _collection(geometries, properties):
    return {'type': 'FeatureCollection', 'features': [
        {'type': 'Feature', 'id': str(i), 'geometry': mapping(geom), 'properties': attrs}
        for i, (geom, attrs) in enumerate(zip(geometries, properties, strict=True), 1)]}


def _template(name, crs=LOCAL):
    return {'name': name, 'map_scale': 1000, 'crs': crs}


def _saved(bridge, geometry, name='source.wp', crs=LOCAL):
    attrs = {'CODE': 'K', 'AREA': geometry.area, 'PERIMETER': geometry.length}
    create = prepare_creation if crs == LOCAL else prepare_modern_crs_creation
    create(bridge, _collection([geometry], [attrs]), _template(name, crs), 'source')
    return Path(bridge.apply('source')['output'])


@pytest.mark.parametrize('geometry,operation,parameters,expected', [
    (BAND, 'geometry.simplify', {'tolerance': 8}, 8000),
    (BAND, 'geometry.buffer', {'distance': 2}, 24044.546193962196),
    (ROCK, 'overlay.clip', {'mask': mapping(box(2, 2, 156, 92))}, 8102),
    (Polygon(ISLAND), 'overlay.difference', {'mask': mapping(box(25, 25, 30, 30))}, 2170),
], ids=['thin-stratum', 'two-metre-buffer', 'rock-with-holes', 'island-difference'])
def test_native_wp_measures(tmp_path, geometry, operation, parameters, expected):
    bridge = Bridge(tmp_path)
    path = _saved(bridge, geometry)
    digest = file_sha256(path)
    prepared = prepare_file_operation(bridge, operation, str(path), digest, _template('out.wp'), parameters, 'edit')
    reader = Reader(bridge.apply('edit')['output'])
    assert len(reader.geom) == 1
    result = reader.geom[0]
    assert abs(result.area - expected) < 1e-6
    assert abs(result.area - geometry.area) > 1
    for key in ('AREA', '面积'):
        assert abs(reader.data[key].iat[0] - result.area) < 1e-6
    for key in ('PERIMETER', '周长'):
        assert abs(reader.data[key].iat[0] - result.length) < 1e-6
    assert file_sha256(path) == digest
    if operation == 'geometry.simplify':
        assert prepared['qa']['min_area_retention_ratio'] == .5
        assert prepared['qa']['max_hausdorff_displacement'] == pytest.approx(geometry.hausdorff_distance(result))


@pytest.mark.parametrize('constraint', [{'min_area_ratio': .99}, {'max_displacement': 1.}])
def test_simplification_limits_are_per_face(tmp_path, constraint):
    bridge = Bridge(tmp_path)
    with pytest.raises(BridgeError, match=next(iter(constraint))):
        prepare_vector_operation(bridge, 'geometry.simplify', _collection([BAND], [{}]),
                                 _template('out.wp'), {'tolerance': 8, **constraint}, 'thin')


def test_large_multipart_face_cannot_hide_thin_stratum_loss(tmp_path):
    bridge = Bridge(tmp_path)
    geometry = MultiPolygon([BAND, box(0, 100, 2000, 2100)])
    with pytest.raises(BridgeError, match=r'SIMPLIFY_AREA_LOSS: 0\.5 '):
        prepare_vector_operation(bridge, 'geometry.simplify', _collection([geometry], [{}]),
                                 _template('thin.wp'), {'tolerance': 8, 'min_area_ratio': .99}, 'thin')


@pytest.mark.parametrize('operation,parameters', [
    ('geometry.dissolve', {'field': 'CODE'}),
    ('topology.snap_grid', {'grid_size': 1}),
    ('correction.affine', {'matrix': [3, 0, 0, 2, 5, 9]}),
])
def test_mixed_case_geometry_fields_and_input_immutability(tmp_path, operation, parameters):
    bridge = Bridge(tmp_path)
    area = ('MpArEa', 'Shape_Area')
    length = ('mppErimeter', 'SHAPE_LEN', 'Length', 'MpLength')
    attrs = dict.fromkeys(area + length, 999.)
    attrs['CODE'] = 'Q'
    features = _collection([box(0, 0, 1.2, 2), box(1.2, 0, 2.9, 2)], [attrs, attrs])
    prepare_vector_operation(bridge, operation, features, _template('out.wp'), parameters, 'edit')
    reader = Reader(bridge.apply('edit')['output'])
    assert len(reader.geom) == (1 if operation == 'geometry.dissolve' else 2)
    for i, geom in enumerate(reader.geom):
        for key in area + length:
            expected = geom.area if key in area else geom.length
            assert abs(reader.data[key].iat[i] - expected) < 1e-6
            assert attrs[key] == 999.


def test_exploded_line_measure_is_per_record(tmp_path):
    bridge = Bridge(tmp_path)
    line = LineString([(0, 0), (10, 0)])
    prepare_vector_operation(bridge, 'overlay.difference', _collection([line], [{'Length': 10., 'AREA': 27}]),
                             _template('out.wl'), {'mask': mapping(box(2, -1, 6, 1))}, 'cut')
    reader = Reader(bridge.apply('cut')['output'])
    assert sorted(reader.data['Length'].tolist()) == [2., 4.]
    assert reader.data['AREA'].tolist() == [27, 27]


def test_source_crs_relabel_rejected_and_real_transform_allowed(tmp_path):
    bridge = Bridge(tmp_path)
    path = _saved(bridge, box(119.99, 29.99, 120.01, 30.01), crs=GEO)
    digest = file_sha256(path)
    for operation, parameters in [('geometry.buffer', {'distance': 2}),
                                  ('projection.transform', {'source_crs': PROJECTED})]:
        with pytest.raises(BridgeError, match='CRS_MISMATCH'):
            prepare_file_operation(bridge, operation, str(path), digest, _template('bad.wp', PROJECTED),
                                   parameters, 'bad')
    prepare_file_operation(bridge, 'projection.transform', str(path), digest, _template('ok.wp', PROJECTED),
                           {'source_crs': GEO}, 'project')
    path = Path(bridge.apply('project')['output'])
    reader = Reader(path)
    assert resolve_effective_crs(path, reader).to_epsg() == 4549
    assert reader.geom[0].area > 1e6
    assert abs(reader.data['AREA'].iat[0] - reader.geom[0].area) < 1e-6


def test_unknown_crs_bounds_checked_without_rejecting_valid_declarations(tmp_path):
    bridge = Bridge(tmp_path)
    with pytest.raises(BridgeError, match='CRS_MISMATCH'):
        prepare_vector_operation(bridge, 'geometry.buffer', _collection([Point(120, 30)], [{}]),
                                 _template('bad.wp', PROJECTED), {'distance': 2}, 'wrong')
    path = _saved(bridge, box(500000, 2800000, 500100, 2800100))
    prepare_file_operation(bridge, 'geometry.buffer', str(path), file_sha256(path), _template('ok.wp', PROJECTED),
                           {'distance': 2}, 'valid')
    assert read_crs_sidecar(bridge.apply('valid')['output'])[1].to_epsg() == 4549


def test_weak_seven_parameter_geometry_requires_verified_checkpoints():
    controls = [dict(source=x, target=[x[0], x[1], x[1]])
                for x in [[0, 0, 0], [1000, 0, 0], [2000, .001, 0], [3000, 0, 0]]]
    args = ('similarity3d', controls, FRAME, .002)
    bad = [{'source': [1500, 1000, 0], 'target': [1500, 1000, 0]}]
    for kwargs in ({}, {'checkpoints': bad}, {'checkpoints': bad, 'max_checkpoint_error': .01}):
        with pytest.raises(BridgeError, match='CONTROL_ILL_CONDITIONED: nearly collinear/coplanar'):
            fit_control_transform(*args, **kwargs)
    # Known 45 degree rotation about the long axis is an independent check.
    good = [{'source': [1500, 1000, 0], 'target': [1500, 500 * 2**.5, 500 * 2**.5]}]
    result = fit_control_transform(*args, checkpoints=good, max_checkpoint_error=.002)
    assert result['design_condition_number'] > 1e5
    assert result['linear_condition_number'] == pytest.approx(1.)
    assert result['geometry_conditioning'] == 'ILL_CONDITIONED' and result['warnings']
    values = result['control_singular_values']
    assert len(values) == 3 and values[0] / values[1] > 1e6
    assert result['fit']['max_error'] < .0003
    # A deliberately permissive tolerance exposes the original extrapolation error.
    stress = fit_control_transform(*args, checkpoints=bad, max_checkpoint_error=1000.)
    assert stress['independent_checkpoints']['max_error'] == pytest.approx(765.367, abs=.001)


def test_affine_design_and_well_spread_planar_seven_parameter_fit():
    plane = {'kind': 'planar', 'unit': 'metre', 'axis_order': 'xy'}
    weak = [dict(source=p, target=p) for p in ([0, 0], [1000, .001], [3000, 0])]
    with pytest.raises(BridgeError, match='CONTROL_ILL_CONDITIONED'):
        fit_control_transform('affine2d', weak, plane, .01)
    healthy = [dict(source=p, target=p) for p in ([0, 0, 0], [100, 0, 0], [0, 100, 0])]
    result = fit_control_transform('similarity3d', healthy, FRAME, .01)
    assert result['geometry_conditioning'] == 'WELL_CONDITIONED'
    assert result['design_condition_number'] < 10


def test_geological_palette_and_compatible_aliases():
    rules = json.loads((ROOT / 'data/standards/cartography-rules-v1.json').read_bytes())
    codes = rules['codes']
    strata = 'Q N E K J T P C D S O Є Pt Ar'.split()
    rocks = 'γ δ ν Σ β'.split()
    for key in [*strata, *rocks, '∈', 'Cm']:
        rule = codes[key]
        assert rule['name'] and rule['color_codes']
        rgb = rule['recommended_rgb']
        assert len(rgb) == 3 and all(type(v) is int and 0 <= v <= 255 for v in rgb)
        assert any(all(a <= v <= b for a, v, b in zip(lo, rgb, hi, strict=True)) for lo, hi in rule['rgb'])
    assert codes['∈']['recommended_rgb'] == codes['Cm']['recommended_rgb'] == codes['Є']['recommended_rgb']


def test_alternative_2k_sheet_numbers_are_north_to_south():
    codes = [f'H49H192097-{i}' for i in range(1, 10)]
    children = map_sheets('decode', {'codes': codes}, GEO)['sheets']
    assert children[4]['code'] == 'H49H192097-5'
    for index, child in enumerate(children):
        y, x = divmod(index, 3)
        canonical = f'H49I{574+y:03d}{289+x:03d}'
        expected = map_sheets('decode', {'codes': [canonical]}, GEO)['sheets'][0]
        assert child['map_scale'] == 2000 and child['geographic_bounds'] == expected['geographic_bounds']
    for invalid in ('H49H192097-0', 'H49H192097-10', 'H49G001001-5', 'H49H193097-5', 'H49H000097-1'):
        with pytest.raises(BridgeError, match='SHEET_CODE'):
            map_sheets('decode', {'codes': [invalid]}, GEO)


@pytest.mark.parametrize('epsg,easting', [(4528, 40500000), (4549, 500000)])
@pytest.mark.parametrize('part', ['border', 'grid', 'labels'])
def test_cgcs2000_map_frame_bundle(tmp_path, epsg, easting, part):
    bridge = Bridge(tmp_path)
    crs = {'definition': f'EPSG:{epsg}', 'axis_order': 'xy'}
    name = 'frame.wt' if part == 'labels' else 'frame.wl'
    parameters = {'geographic_bounds': [119.9, 30, 120.1, 30.2], 'grid_step_degrees': .1, 'geographic_crs': GEO}
    prepare_map_frame(bridge, part, parameters, _template(name, crs), 'frame')
    output = Path(bridge.apply('frame')['output'])
    contract, actual = read_crs_sidecar(output)
    assert actual.to_epsg() == epsg and contract['file_sha256'] == file_sha256(output)
    reader = Reader(output)
    assert resolve_effective_crs(output, reader).to_epsg() == epsg
    assert all(abs(geom.centroid.x - easting) < 12000 for geom in reader.geom)
    if part == 'border':
        assert reader.geom[0].is_closed


def test_shared_drillhole_workbook_is_parsed_once_and_every_binding_checked(tmp_path, monkeypatch):
    workbook = Workbook()
    workbook.remove(workbook.active)
    for section, rows in {
        'collar': [('A', 40500000, 2800000, 300)],
        'survey': [('A', 0, 0, 10), ('A', 100, 5, 10)],
        'lithology': [('A', 0, 50, '灰岩')],
        'assay': [('A', 10, 12, 'Cu', .3, '%')],
    }.items():
        sheet = workbook.create_sheet(section)
        sheet.append(geology_section.REQUIRED[section])
        for row in rows:
            sheet.append(row)
    path = tmp_path / 'ledger.xlsx'
    workbook.save(path)
    workbook.close()
    digest = file_sha256(path)
    sources = {key: {'file': str(path), 'expected_sha256': digest} for key in geology_section.REQUIRED}
    frame = {'crs': LOCAL, 'vertical_unit': 'metre', 'vertical_datum': 'Test',
             'azimuth_reference': 'grid_north', 'inclination_reference': 'vertical_down'}
    opens = []
    original = geology_section.load_workbook

    def counted(*args, **kwargs):
        opens.append(1)
        return original(*args, **kwargs)

    monkeypatch.setattr(geology_section, 'load_workbook', counted)
    result = geology_section.read_drillhole_ledger(sources, frame)
    assert result['sources'] == [{'file': str(path.resolve()), 'sha256': digest}]
    assert result['assays']['A']['Cu'][0]['value'] == .3
    sources['assay']['expected_sha256'] = '0' * 64
    with pytest.raises(BridgeError, match='STALE_SOURCE'):
        geology_section.read_drillhole_ledger(sources, frame)
    assert len(opens) == 1


def test_section_shared_strokes_have_one_visible_edge_and_complete_lineage():
    lines = [LineString([(0, 0), (4, 0)]), LineString([(2, 0), (4, 0)]), LineString([(3, 0), (3, 1)])]
    drawing = _collection(lines, [{'ROLE': 'frame'}, {'ROLE': 'assay'}, {'ROLE': 'tick'}])
    for i, row in enumerate(drawing['features']):
        row['style'] = {'color': i + 1}
    noded, shared = chart_linework(drawing)
    records = {row['id']: row for row in noded['features']}
    assert len(records) == 4 and len(shared) == 2
    assert sum(shape(row['geometry']).length for row in records.values()) == 5
    for identity, contributors in shared.items():
        assert [row['id'] for row in contributors] == ['1', '2']
        assert records[identity]['properties']['ROLE'] == 'assay'
        assert records[identity]['style']['color'] == 2


def _dependency_graph():
    graph = nx.DiGraph()
    for path in ROOT.rglob('*.py'):
        parts = path.relative_to(ROOT.parent).with_suffix('').parts
        if any(not part.isidentifier() for part in parts):
            continue
        package = '.'.join(parts[:-1])
        name = package if path.stem == '__init__' else '.'.join(parts)
        graph.add_node(name)
        for node in ast.walk(ast.parse(path.read_text(encoding='utf-8-sig'))):
            if isinstance(node, ast.Import):
                graph.add_edges_from((name, item.name) for item in node.names)
            elif isinstance(node, ast.ImportFrom):
                module = resolve_name('.' * node.level + (node.module or ''), package)
                graph.add_edge(name, module)
                graph.add_edges_from((name, module + '.' + item.name) for item in node.names)
    return graph


def test_raster_and_terrain_have_no_import_cycles_even_through_other_packages():
    graph = _dependency_graph()
    domains = 'gcp_correction grid_analysis native_raster native_tin terrain tin_edit'.split()
    names = {'mapgis_agent.' + name for name in domains}
    assert names <= graph.nodes
    for component in nx.strongly_connected_components(graph):
        if component & names:
            assert len(component) == 1 and not any(graph.has_edge(name, name) for name in component), component


def _cc(node):
    def cost(child):
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
            return 0
        value = isinstance(child, (ast.If, ast.IfExp, ast.For, ast.AsyncFor, ast.While, ast.ExceptHandler, ast.match_case))
        if isinstance(child, ast.BoolOp):
            value = len(child.values) - 1
        if isinstance(child, ast.comprehension):
            value = 1 + len(child.ifs)
        return value + sum(cost(descendant) for descendant in ast.iter_child_nodes(child))
    return 1 + sum(cost(statement) for statement in node.body)


def test_domain_function_complexity():
    modules = """_vector_ops vector control_transform map_sheets cartography volume
        volume_native volume_plot _volume_helpers native_scene tin_scene native_tin
        native_terrain native_raster terrain grid_analysis gcp_correction visibility
        hydrology tin_edit scene_flight tin_flight geochemistry_combination geochemistry_statistics
        sample_numbering assay_qa borehole_charts geology_section candidates""".split()
    packages = 'raster_runtime terrain_runtime volume_codec drilling geochem'.split()
    files = [ROOT / f'{name}.py' for name in modules]
    for package in packages:
        files.extend((ROOT / package).rglob('*.py'))
    failures = {}
    for path in files:
        tree = ast.parse(path.read_text(encoding='utf-8'))
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and _cc(node) > 45:
                failures[f'{path.name}:{node.lineno} {node.name}'] = _cc(node)
    assert not failures
