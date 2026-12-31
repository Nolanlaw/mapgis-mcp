"""Native business and UI boundaries, with real saved-file and pixel readback."""
import ast
from importlib.util import resolve_name
import json
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import networkx as nx
import numpy as np
import pytest
import rasterio
from shapely.geometry import LineString, Point, box, mapping

from mapgis_agent import native_project, private_control, ui_macros
from mapgis_agent.core import Bridge
from mapgis_agent.creation import prepare_modern_crs_creation
from mapgis_agent.foundation import BridgeError, file_sha
from mapgis_agent.io.crs_sidecar import read_crs_sidecar, sidecar_path
from mapgis_agent.page_elements import prepare_page_element
from mapgis_agent.plot_export import _check_format
from mapgis_agent.snapshot import read_snapshot
from test_native_raster import native_settings
from test_page_elements import template
from test_native_wp import wp_case as wp_case


SRC = Path(__file__).resolve().parents[1] / 'src' / 'mapgis_agent'
VIEW = {'native_bounds': [0, 0, 200, 100], 'paper_mm': [200, 100], 'coordinate_frame': 'native'}


CLUSTER = """
native_append native_com native_legend native_project_parameters native_msd native_project
native_plot sdk_flow sdk_catalog project_workspace multimedia plot_export map_series page_elements
native_ui_core native_ui_tree _ui_dispatch private_control private_capture ui_macros
""".split()


def _cluster_files():
    yield from (SRC / f'{name}.py' for name in CLUSTER)
    for package in ('native_business', 'native_ui'):
        yield from (SRC / package).rglob('*.py')


def _imports(path):
    package = '.'.join(path.parent.relative_to(SRC.parent).parts)
    for node in ast.walk(ast.parse(path.read_bytes())):
        if isinstance(node, ast.Import):
            yield from (alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = resolve_name('.' * node.level + (node.module or ''), package)
            yield base
            yield from (base + '.' + alias.name for alias in node.names)


def test_static_graph_has_no_append_com_or_macro_control_cycle():
    # Include imports inside functions and indirect paths through extracted packages.
    paths = {'.'.join(p.relative_to(SRC.parent).with_suffix('').parts).removesuffix('.__init__'): p
             for p in SRC.rglob('*.py')}
    graph = nx.DiGraph()
    for module, path in paths.items():
        graph.add_node(module)
        graph.add_edges_from((module, dep) for dep in _imports(path) if dep in paths)
    com, append, control, macro = ['mapgis_agent.' + name for name in
                                   ('native_com', 'native_append', 'private_control', 'ui_macros')]
    assert not nx.has_path(graph, com, append)
    assert not nx.has_path(graph, append, com)
    assert graph.has_edge(control, macro)
    assert not nx.has_path(graph, macro, control)
    for group in nx.strongly_connected_components(graph):
        if group.intersection({com, append, control, macro}):
            assert len(group) == 1, group
    common = 'mapgis_agent.native_business.com_common'
    assert set(graph.successors(common)) <= {'mapgis_agent.foundation', 'mapgis_agent.native_runtime'}
    for path in _cluster_files():
        for node in ast.walk(ast.parse(path.read_bytes())):
            if isinstance(node, ast.ImportFrom) and node.module in {'core', 'raster'}:
                assert not {a.name for a in node.names}.intersection(
                    {'BridgeError', 'sha', 'file_sha', 'file_sha256', 'json_text', 'scalar'}), path


def _complexity(node):
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
        return 0
    count = int(isinstance(node, (ast.If, ast.IfExp, ast.For, ast.AsyncFor, ast.While,
                                  ast.ExceptHandler, ast.match_case)))
    if isinstance(node, ast.BoolOp):
        count += len(node.values) - 1
    if isinstance(node, ast.comprehension):
        count += 1 + len(node.ifs)
    return count + sum(map(_complexity, ast.iter_child_nodes(node)))


def test_all_cluster_functions_have_complexity_at_most_45():
    scores = {}
    for path in _cluster_files():
        for node in ast.walk(ast.parse(path.read_bytes())):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                key = (path.relative_to(SRC).as_posix(), node.name, node.lineno)
                scores[key] = 1 + sum(map(_complexity, node.body))
    assert scores
    assert not {name: cc for name, cc in scores.items() if cc > 45}


def _vector(bridge, key, epsg=4528, suffix='wl'):
    x = 40500000 if epsg == 4528 else 500000
    y = 2800000
    geom = {'wt': Point(x, y), 'wl': LineString([(x, y), (x + 40, y + 20)]),
            'wp': box(x, y, x + 20, y + 20)}[suffix]
    features = {'type': 'FeatureCollection', 'features': [
        {'type': 'Feature', 'id': key, 'geometry': mapping(geom), 'properties': {'ID': 1}}]}
    settings = {'name': f'{key}.{suffix}', 'map_scale': 50000,
                'crs': {'axis_order': 'xy', 'definition': f'EPSG:{epsg}'}}
    prepare_modern_crs_creation(bridge, features, settings, key)
    result = bridge.apply(key)
    return {'file': result['output'], 'expected_sha256': result['candidate_sha256']}


def _project(bridge, layers):
    native_project.prepare_native_project(bridge, layers, {'coordinate_frame': 'native'}, 'assemble')
    return bridge.apply('assemble')


def _check_layer(path):
    contract, crs = read_crs_sidecar(path)
    assert contract['file_name'] == path.name
    assert contract['file_sha256'] == file_sha(path)
    assert crs.to_epsg() == read_snapshot(path).effective_crs.to_epsg() == 4528


def test_mpj_real_reopen_rebinds_sidecars_and_checks_replacement_frame(tmp_path):
    bridge = Bridge(tmp_path)
    native_settings(tmp_path)
    layers = [_vector(bridge, kind, suffix=kind) for kind in ('wt', 'wl', 'wp')]
    before = [sidecar_path(layer['file']).read_bytes() for layer in layers]
    result = _project(bridge, layers)
    project = result['output'], result['candidate_sha256']
    reopened = native_project.native_project_info(tmp_path, *project)
    assert len(reopened['layers']) == 3
    for i, layer in enumerate(reopened['layers'], 1):
        path = Path(layer['file'])
        assert path.parent == Path(result['output']).parent
        assert path.stem == f'layer-{i:03d}'
        _check_layer(path)
    assert [sidecar_path(layer['file']).read_bytes() for layer in layers] == before
    other = _vector(bridge, 'different', 4549)
    with pytest.raises(BridgeError, match='PROJECT_REPLACEMENT_COORDINATE_FRAME'):
        native_project.prepare_project_edit(bridge, *project, [
            {'source_index': 2, 'replacement': other}], 'wrong-zone')
    native_project.prepare_project_edit(bridge, *project, [
        {'source_index': 2, 'replacement': layers[1]}, {'source_index': 1}, layers[2]], 'update')
    updated = Path(bridge.apply('update')['output']).parent
    for name in ('input-002.wl', 'input-001.wt', 'new-003.wp'):
        _check_layer(updated / name)
    assert not (updated / 'input-003.wp.crs.json').exists()


def test_mpj_companion_is_frozen_until_apply(tmp_path, monkeypatch):
    bridge = Bridge(tmp_path)
    layer = _vector(bridge, 'source')
    marker = sidecar_path(layer['file'])
    data = json.loads(marker.read_bytes())
    data['extension'] = {'retain': True}
    marker.write_text(json.dumps(data), encoding='utf8')
    monkeypatch.setattr(native_project, 'backend_configuration', lambda root: (None, None))

    def fake_call(exe, bas, mode, source, target, folder):
        if mode == 'create':
            target.write_bytes(b'mock native project')
        return {'pid': 1 if mode == 'create' else 2}, [{'kind': 0, 'active': 1}]

    monkeypatch.setattr(native_project, '_project_call', fake_call)
    prepared = native_project.prepare_native_project(bridge, [layer], {'coordinate_frame': 'native'}, 'mock')
    copied = Path(prepared['stage']) / 'files/layer-001.wl'
    _check_layer(copied)
    assert read_crs_sidecar(copied)[0]['extension'] == data['extension']
    marker.write_bytes(marker.read_bytes() + b' ')
    with pytest.raises(BridgeError, match='STALE_SOURCE'):
        bridge.apply('mock')
    data['file_sha256'] = '0' * 64
    marker.write_text(json.dumps(data), encoding='utf8')
    with pytest.raises(BridgeError, match='CRS_SIDECAR_STALE'):
        native_project.prepare_native_project(bridge, [layer], {'coordinate_frame': 'native'}, 'stale')


@pytest.mark.parametrize('anchor', [[199, 99], [199, 50], [50, 99], [0, 50], [30, 0]])
def test_title_box_must_fit_inside_paper(tmp_path, anchor):
    params = {'view': VIEW, 'anchor_mm': anchor, 'element_id': 'title', 'text': '区域地质图'}
    with pytest.raises(BridgeError, match='^PAGE_ELEMENT_OUT_OF_BOUNDS:'):
        prepare_page_element(Bridge(tmp_path), 'page.title', params, template('title.wt'), 'title')


@pytest.mark.parametrize('part,name', [('page.scale_bar', 'scale.wl'), ('page.scale_labels', 'scale.wt')])
def test_scale_checks_effective_crs_instead_of_the_zero_header(tmp_path, part, name):
    bridge = Bridge(tmp_path)
    layer = _vector(bridge, 'ground')
    params = {'view': VIEW, 'anchor_mm': [10, 20], 'element_id': 'scale', 'distance_metres': 100,
              'metres_per_native_unit': 50, 'layers': [layer]}
    with pytest.raises(BridgeError, match='PAGE_SCALE_UNIT_MISMATCH'):
        prepare_page_element(bridge, part, params, template(name), 'bad-scale')
    params['metres_per_native_unit'] = 1
    prepare_page_element(bridge, part, params, template(name), 'scale')
    assert bridge.apply('scale')['state'] == 'APPLIED'


def _check_tiff(folder, pixels):
    path = folder / 'page.tif'
    with rasterio.open(path, 'w', driver='GTiff', width=300, height=300, count=3, dtype='uint8') as ds:
        ds.write(pixels)
    context = {'ghostscript': {'executable': 'unused'}, 'paper_mm': [25.4, 25.4],
               'size_px': [300, 300], 'dpi': 300}
    return _check_format(folder, context, 'tiff', path)


def test_tiff_requires_real_ink_and_accepts_frame_line_and_symbol(tmp_path):
    pixels = np.full((3, 300, 300), 255, dtype=np.uint8)
    with pytest.raises(BridgeError, match='PLOT_EXPORT_EMPTY_IMAGE'):
        _check_tiff(tmp_path, pixels)
    pixels[:, 150, 150] = 0
    with pytest.raises(BridgeError, match='PLOT_EXPORT_INSUFFICIENT_INK'):
        _check_tiff(tmp_path, pixels)
    pixels[:, 20:280:19, 40] = 0
    with pytest.raises(BridgeError, match='PLOT_EXPORT_INSUFFICIENT_INK'):
        _check_tiff(tmp_path, pixels)
    pixels.fill(255)
    pixels[:, 149:152, 149:152] = 0
    assert _check_tiff(tmp_path, pixels)['ink_pixels'] == 9
    pixels.fill(255)
    pixels[:, 10, 10:291] = 0
    assert _check_tiff(tmp_path, pixels)['ink_pixels'] == 281
    pixels[:, 290, 10:291] = 0
    pixels[:, 10:291, [10, 290]] = 0
    assert _check_tiff(tmp_path, pixels)['ink_pixels'] == 1120


@pytest.mark.parametrize('old_receipt', [False, True])
def test_interrupted_tiff_rejects_sparse_content_and_keeps_existing_pdf(tmp_path, monkeypatch, old_receipt):
    from mapgis_agent.plot_export import reconcile_plot_export
    from test_plot_export_recovery import interrupted_pdf

    bridge, _, stage, commands = interrupted_pdf(tmp_path, monkeypatch)
    root = stage / 'formats/tiff'
    attempt = json.loads((root / 'attempt.json').read_bytes())
    folder = root / attempt['directory']
    path = folder / 'map.tif'
    data = np.full((3, 144, 288), 255, dtype=np.uint8)
    data[:, 30, 30] = 0
    with rasterio.open(path, 'w', driver='GTiff', width=288, height=144, count=3, dtype='uint8') as ds:
        ds.write(data)
    digest = file_sha(path)
    if old_receipt:
        # Older exports could validate a single pixel. Never replace an acknowledged file.
        completed = {'command': attempt['command'], 'returncode': 0, 'output_sha256': digest}
        checks = {'size_px': [288, 144], 'dpi': 144, 'ink_pixels': 1}
        saved = {'context_sha256': attempt['context_sha256'], 'sha256': digest, 'checks': checks}
        (folder / 'process.json').write_text(json.dumps(completed), encoding='utf8')
        (folder / 'validated.json').write_text(json.dumps(saved), encoding='utf8')
        with pytest.raises(BridgeError, match='PLOT_EXPORT_INSUFFICIENT_INK'):
            reconcile_plot_export(bridge, 'export')
        assert not (stage / 'files/map.tif').exists()
        assert len(commands) == 1
    else:
        result = reconcile_plot_export(bridge, 'export')
        assert result['reused_formats'] == ['pdf'] and result['newly_converted_formats'] == ['tiff']
        retained = result['conversions']['tiff']['retained_incomplete_candidate']
        assert retained['file'] == str(path) and retained['sha256'] == digest
        assert retained['reason'].startswith('PLOT_EXPORT_INSUFFICIENT_INK')
        assert 'span 0px' in retained['reason']
        assert result['checks']['tiff']['ink_pixels'] == 288 * 144
        assert sum('-sDEVICE=tiff24nc' in command for command in commands) == 1
    assert sum('-sDEVICE=pdfwrite' in command for command in commands) == 1
    assert file_sha(path) == digest


def test_open_resolves_native_start_only_after_authorization(tmp_path, monkeypatch):
    bridge = Bridge(tmp_path)
    calls = []

    def stop(*args, **kwargs):
        calls.append(args)
        raise RuntimeError('intercepted start')

    def forbidden(*args, **kwargs):
        pytest.fail('client was cached or started before authorization')

    monkeypatch.setattr(private_control.NativeUIClient, 'start', forbidden)
    with pytest.raises(BridgeError, match='AUTHORIZATION_REQUIRED'):
        private_control.private_control(bridge, 'open', module='reports', session_id='denied')
    assert not calls and not (tmp_path / 'work/private-controls').exists()

    exe = tmp_path / 'program/reports.exe'
    exe.parent.mkdir()
    exe.write_bytes(b'test fixture, never executed')
    config = {'native_general_private_ui': True, 'mapgis_installation': str(tmp_path)}
    (tmp_path / 'config.local.json').write_text(json.dumps(config), encoding='utf8')
    profile = {'executable': exe.name, 'sha256': file_sha(exe)}
    monkeypatch.setattr(private_control, '_profile', lambda: {'modules': {'reports': profile}})
    monkeypatch.setattr('mapgis_agent.native_backend.ensure_license_server', lambda *args: None)
    monkeypatch.setattr(private_control, 'NativeUIClient', SimpleNamespace(start=stop))
    with pytest.raises(RuntimeError, match='intercepted start'):
        private_control.private_control(bridge, 'open', module='reports', session_id='allowed')
    assert len(calls) == 1 and calls[0][0] == exe


def test_macro_uses_injected_actions_and_bound_paths(tmp_path):
    calls = []

    def action(bridge, verb, *, session_id):
        calls.append((session_id, verb))
        return {'bindings': {'out': {'role': 'output', 'file': str(tmp_path/'work/output')}}}

    def resolve(value):
        calls.append(value)
        return private_control._relative(value)

    runner = ui_macros.VerifiedUIMacroRunner.with_callbacks(
        Bridge(tmp_path), 'bound', action_runner=action, path_resolver=resolve)
    check = {'binding': 'out', 'member': 'nested/layer.wt'}
    assert runner._files([check]) == [(tmp_path/'work/output/nested/layer.wt', check, None)]
    assert calls == [('bound', 'status'), 'nested/layer.wt']
    with pytest.raises(BridgeError, match='RELATIVE_PATH'):
        runner._files([dict(check, member='../outside.wt')])


def test_private_capture_script_still_has_its_own_cli(tmp_path):
    script = SRC / 'private_capture.py'
    result = subprocess.run([sys.executable, '-s', '-B', '-X', 'utf8', str(script)],
                            cwd=tmp_path, capture_output=True, timeout=15)
    assert result.returncode == 2 and not result.stderr
    if sys.platform == 'win32':
        import os
        spec = tmp_path / 'capture.json'
        spec.write_text(json.dumps({'application': {'pid': os.getpid(), 'start': 0}}), encoding='utf8')
        result = subprocess.run([sys.executable, '-s', '-B', '-X', 'utf8', str(script), str(tmp_path), str(spec)],
                                cwd=tmp_path, capture_output=True, timeout=15)
        assert result.returncode == 1 and b'PRIVATE_CAPTURE_PROCESS_IDENTITY' in result.stderr
        assert not spec.with_suffix('.result.json').exists()


def test_postscript_destination_is_absolute_and_owned_even_if_the_dll_changes_cwd(tmp_path, monkeypatch):
    from mapgis_agent.native_business import plot_paths

    owned = tmp_path / 'longer' / 'mg6_fixture'
    other = tmp_path / 'mg6_fixture'
    owned.mkdir(parents=True)
    other.mkdir()
    monkeypatch.setattr(plot_paths, 'tempfile', SimpleNamespace(gettempdir=lambda: str(tmp_path)))
    alias = SimpleNamespace(path=owned)
    for name in ('map.ps', 'candidate.ps'):
        destination = Path(plot_paths.postscript_path(alias, name))
        assert destination.is_absolute() and destination == owned / name
        assert not (other / name).exists()
    with pytest.raises(BridgeError, match='PLOT_OUTPUT_PATH'):
        plot_paths.postscript_path(SimpleNamespace(path=Path('relative')), 'map.ps')
    with pytest.raises(BridgeError, match='PLOT_OUTPUT_PATH'):
        plot_paths.postscript_path(alias, '../outside.ps')


def test_project_plot_uses_original_module_hook_and_recovers_once(tmp_path, monkeypatch):
    from test_project_plot_recovery import produce_interrupted

    bridge, _, completed = produce_interrupted(tmp_path, monkeypatch)
    assert len(completed) == 1
    stage = Path(bridge.status('plot')['stage'])
    digest = file_sha(stage / 'map.ps')
    result = native_project.reconcile_project_plot(bridge, 'plot')
    assert result['state'] == 'PREPARED' and result['replayed'] is False
    assert result['native_execution']['pid'] == completed[0]['pid']
    assert len(completed) == 1 and file_sha(stage / 'map.ps') == digest


def test_producer_identity_and_recovery_without_replaying_child(tmp_path):
    from mapgis_agent.native_business import reconcile_helpers as recovery

    recovery.record_producer(tmp_path)
    marker = tmp_path / 'producer.json'
    with pytest.raises(BridgeError, match='ARTIFACT_PRODUCER_RUNNING'):
        recovery.require_stopped_producer(tmp_path)
    identity = json.loads(marker.read_bytes())
    identity['start'] -= 10
    marker.write_text(json.dumps(identity), encoding='utf8')
    recovery.require_stopped_producer(tmp_path)
    receipt = {'stage': str(tmp_path), 'state': 'RUNNING', 'payload': {'key': 'value'}}
    bridge = SimpleNamespace(status=lambda _: receipt, destination_path=Path)
    folder = tmp_path / 'native'
    folder.mkdir()
    log = folder / 'native-com.json.stdout'
    host = {'event': 'host', 'pid': 183, 'bits': 32, 'dep_flags': 0, 'desktop': 'owned'}
    log.write_text(json.dumps(host), encoding='utf8')
    with pytest.raises(BridgeError, match='NATIVE_CANDIDATE_INCOMPLETE'):
        recovery.recover_native(bridge, 'request', None, 'no replay')
    log.write_text(json.dumps(host) + '\n{"event": "complete"}\n', encoding='utf8')

    def finish(b, request_id, stage, payload, execution, events, recovered):
        assert (b, request_id, stage, payload) == (bridge, 'request', tmp_path, receipt['payload'])
        assert execution['pid'] == 183 and events[-1]['event'] == 'complete'
        return recovered

    assert recovery.recover_native(bridge, 'request', finish, 'no replay') is True
    marker.write_text('{}', encoding='utf8')
    with pytest.raises(BridgeError, match='ARTIFACT_PRODUCER_IDENTITY_UNAVAILABLE'):
        recovery.require_stopped_producer(tmp_path)


def test_bound_file_action_waits_for_stable_dialog_and_never_reposts(tmp_path):
    from mapgis_agent.native_ui_core import digest

    generations = iter([1, 2, 2, 3])
    posted = []

    def control(bridge, verb, *, session_id, **kwargs):
        if verb == 'observe':
            generation = next(generations)
            snapshot = {'windows': [{'hwnd': generation, 'class': 'Edit'}]}
            return {'state': 'OBSERVED', 'snapshot': snapshot, 'snapshot_sha256': digest(snapshot),
                    'token': str(generation)}
        assert verb == 'act'
        posted.append((kwargs['token'], kwargs['parameters']['hwnd']))
        return {'state': 'POSTED_NOT_COMPLETION_PROOF'}

    runner = ui_macros.VerifiedUIMacroRunner.with_callbacks(
        Bridge(tmp_path), 'stable', action_runner=control, path_resolver=private_control._relative)
    action = {'operation': 'set_text', 'binding': 'project', 'target': {'window': {'class': 'Edit'}}}
    steps = [{'action': action, 'postconditions': [{'changed': True}]}]
    assert runner.run(steps, request_id='dialog')['state'] == 'VERIFIED'
    assert runner.run(steps, request_id='dialog')['reconciled']
    assert posted == [('2', 2)]


def test_scaled_legacy_metre_projection_uses_raw_drawing_factor(tmp_path):
    from mapgis_agent.creation import prepare_creation
    from test_created_scaled_bounds import TM

    bridge = Bridge(tmp_path)
    feature = {'type': 'Feature', 'id': 'line', 'properties': {'ID': 1},
               'geometry': mapping(LineString([(700000, 2880000), (725000, 2900000)]))}
    prepare_creation(bridge, {'type': 'FeatureCollection', 'features': [feature]},
                     {'name': 'scaled.wl', 'map_scale': 50000, 'crs': TM}, 'scaled')
    layer = bridge.apply('scaled')
    params = {'view': VIEW, 'anchor_mm': [10, 20], 'element_id': 'scale', 'distance_metres': 100,
              'metres_per_native_unit': 50,
              'layers': [{'file': layer['output'], 'expected_sha256': layer['candidate_sha256']}]}
    prepare_page_element(bridge, 'page.scale_bar', params, template('scale.wl'), 'scale')
    saved = read_snapshot(bridge.apply('scale')['output'])
    assert saved.geometries[0].length == pytest.approx(2)
    with pytest.raises(BridgeError, match='PAGE_SCALE_UNIT_MISMATCH'):
        prepare_page_element(bridge, 'page.scale_bar', dict(params, metres_per_native_unit=1),
                             template('scale.wl'), 'wrong-scale')


@pytest.mark.parametrize('scale,swap', [([1, -1], True), ([-1, -1], False)])
def test_wp_transformed_walks_preserve_shell_hole_and_directed_owners(wp_case, scale, swap):
    import struct
    from mapgis_agent.native_com import prepare_native_subset
    from mapgis_agent.snapshot import read_native
    from mapgis_agent.topology import validate_wp_topology

    bridge, source = wp_case
    native_settings(bridge.root)
    digest = file_sha(source)
    transform = {'scale': scale, 'rotation_degrees': 0, 'translation': [0, 0],
                 'order': ['scale', 'rotate', 'translate'], 'coordinate_frame': 'source'}
    result = prepare_native_subset(bridge, str(source), digest, [1, 2, 3, 4], {'name': 'copy.wp'},
                                   'copy', transform=transform)
    copied = Path(bridge.apply('copy')['output'])
    report = validate_wp_topology(copied)
    assert report['rings'] == 5 and report['shared_arcs'] == 1
    before, _, old = read_native(source)
    after, _, new = read_native(copied)
    for pair in result['verification']['polygon_subordinate_records']['arc_mapping']:
        old_sides = struct.unpack_from('<2i', before, old[3][0] + 24 * pair['source_record_id'] + 8)
        new_sides = struct.unpack_from('<2i', after, new[3][0] + 24 * pair['output_record_id'] + 8)
        assert new_sides == (old_sides[::-1] if swap else old_sides)
    assert file_sha(source) == digest


def test_workspace_save_preserves_modern_frame_on_edited_checkpoint(tmp_path):
    from mapgis_agent.project_workspace import ProjectWorkspaces
    from mapgis_agent.workspace import NativeWorkspaces

    bridge = Bridge(tmp_path)
    native_settings(tmp_path)
    assembled = _project(bridge, [_vector(bridge, 'ground', suffix='wt')])
    buffers = NativeWorkspaces(bridge)
    workspaces = ProjectWorkspaces(bridge, buffers)
    try:
        opened = workspaces.execute('open', 'map', {'file': assembled['output'],
                                    'expected_sha256': assembled['candidate_sha256']})
        ready = workspaces.execute('set_layer', 'map', {'index': 1, 'state': 2},
                                   opened['revision'], 'editable')
        edited = workspaces.execute('edit', 'map', {
            'index': 1, 'operation': 'point.move',
            'parameters': {'updates': [{'record_id': 1, 'x': 40500008, 'y': 2800009}]}},
            ready['revision'], 'move')
        saved = workspaces.execute('save', 'map', {}, edited['revision'], 'save')
        target = Path(saved['layers'][0]['file'])
        _check_layer(target)
        assert read_snapshot(target).geometries[0].equals(Point(40500008, 2800009))
        workspaces.execute('close', 'map', {}, saved['revision'])
    finally:
        buffers.close_all()
