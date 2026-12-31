"""Compile the frozen FastMCP extraction without importing backend code.

Run this module with extracted_schemas.json to regenerate, or with --check
to verify the checked-in manifests (the extraction is optional for checks).
"""
from __future__ import annotations

import argparse
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path

OUTPUT = Path(__file__).with_name('generated')
# Canonical JSON, preserving registration and property order.
BASELINE = 'abfb43760c83bb85beacb63acd3df778543277ba670c52894f99b12f637a054b'
FAMILIES = {
    'volume': ('volume_source_info', 'read_volume', 'prepare_volume_import', 'prepare_volume_grid',
               'prepare_volume_slice', 'prepare_volume_plot',),
    'native_edit': ('native_legend_info', 'prepare_native_legend', 'native_project_parameters_info',
                    'prepare_project_parameters', 'prepare_native_subset',),
    'cad': ('dxf_source_info', 'prepare_dxf_export', 'prepare_dxf_import',),
    'scan': ('seed_trace', 'register_scan', 'scan_window', 'prepare_georeference',
             'write_georeferenced_window', 'extract_candidates', 'match_scan_windows', 'trace_scan',
             'merge_candidate_tiles',),
    'msd': ('msd_source_info', 'native_msd_info', 'prepare_native_msd', 'prepare_msd_edit',),
    'spatial': ('spatial_query', 'polygon_overlay', 'prepare_spatial_summary',),
    'project': ('project_workspace', 'native_project_info', 'prepare_native_project',
                'prepare_project_edit',),
    'plot': ('prepare_project_plot', 'prepare_map_series', 'prepare_plot_export', 'prepare_native_plot',),
    'cartography': ('system_library_info', 'prepare_system_library', 'projection_points', 'map_sheets',
                    'fit_control_transform', 'prepare_map_frame',),
    'borehole': ('borehole_trajectory', 'apparent_dip', 'read_borehole_workbook',
                 'prepare_borehole_chart',),
    'derived': ('prepare_annotations', 'prepare_seams', 'prepare_attribute_report',),
    'exchange': ('query_attributes', 'prepare_export', 'prepare_import', 'vector_source_info',),
    'terrain': ('analyze_terrain', 'prepare_terrain', 'native_grid_info', 'native_tin_info',
                'prepare_tin_edit', 'prepare_tin_profile', 'prepare_tin_vectors', 'prepare_grid_vectors',
                'prepare_grid_analysis', 'prepare_viewshed', 'line_of_sight', 'prepare_hydrology',),
    'raster': ('prepare_raster_processing', 'prepare_raster_classification', 'prepare_raster_crop',
               'prepare_raster_mosaic', 'prepare_raster_mask', 'raster_source_info',
               'prepare_native_raster', 'prepare_raster_warp', 'prepare_raster_vectorization',
               'prepare_raster_fusion',),
    'tables': ('table_info', 'prepare_table_points', 'prepare_table_join', 'database_info',
               'prepare_database_join', 'prepare_database_writeback',),
    'geochemistry': ('prepare_geochemistry', 'prepare_geochemistry_statistics', 'prepare_assay_qa',
                     'prepare_geochemistry_combination', 'prepare_soil_sampling_grid',
                     'prepare_sediment_sample_numbering',),
    'network': ('analyze_network', 'prepare_network',),
    'scene': ('prepare_native_tin_scene', 'prepare_native_scene',),
    'reconcile': ('reconcile_artifact',),
    'native': ('native_workspace', 'reconcile_native_request', 'native_file_info',
               'prepare_native_operation', 'private_control', 'describe_sdk', 'prepare_sdk_flow',),
    'discovery': ('search_native_help', 'find_operations', 'describe_operation',),
    'vector': ('prepare_creation', 'prepare_vector_operation', 'prepare_multimedia',
               'prepare_attribute_schema', 'read_wp_arcs', 'prepare_delete',),
    'environment': ('get_capabilities', 'get_live_state',),
    'files': ('inspect_file', 'read_features', 'prepare_file_operation', 'make_work_copy',
              'prepare_patch',),
    'transactions': ('apply_patch', 'get_request', 'compare_files', 'verify_request_output',
                     'cancel_request', 'prepare_recovery',),
}
INTERNAL = {'sprint2': 'quality', 'sprint3': 'workflows', 'sprint4': 'interchange'}
CV_TYPES = {
    'SurfaceParameters', 'HydrologyParameters', 'SceneParameters', 'TextureInput',
    'SeedTraceParameters', 'ProfileParameters', 'TinSceneParameters', 'TinEditParameters',
    'TinLineOverlayInput', 'ViewshedParameters', 'LineOfSightParameters',
}


def _references(value):
    if isinstance(value, dict):
        if '$ref' in value:
            yield value['$ref'].removeprefix('#/$defs/')
        for child in value.values():
            yield from _references(child)
    elif isinstance(value, list):
        for child in value:
            yield from _references(child)


def _core_schema(schema: dict) -> set[str]:
    """Replace only optional provider types. Keep transitive defs used by other inputs."""
    definitions = schema.get('$defs', {})
    replaced = set()
    for key, field in schema['properties'].items():
        for branch in field.get('anyOf', [field]):
            ref = branch.get('$ref', '').removeprefix('#/$defs/')
            if ref not in CV_TYPES:
                continue
            replaced.add(ref)
            branch.clear()
            branch['additionalProperties'] = True
            field['title'] = key.replace('_', ' ').title()
            branch['type'] = 'object'
    if replaced:
        pending = set(_references(schema['properties']))
        keep = set()
        while pending:
            name = pending.pop()
            keep.add(name)
            pending.update(set(_references(definitions[name])) - keep)
        if keep:
            schema['$defs'] = {k: v for k, v in definitions.items() if k in keep}
        else:
            del schema['$defs']
    return replaced


def _encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode('utf-8')


def compile_manifests(source: dict) -> dict[str, dict]:
    if sha256(_encode(source)).hexdigest() != BASELINE:
        raise ValueError('Unexpected schema extraction. Review tool changes before updating BASELINE.')
    families = {'mapgis_' + name: family for family, names in FAMILIES.items() for name in names}
    full = {row['name']: row | {'family': families[row['name']]} for row in source['legacy_full']}
    internal = {name: row | {'family': INTERNAL[group]}
                for group, rows in source['internal'].items() for name, row in rows.items()}
    if len(full) != 123 or full.keys() != families.keys() or len(internal) != 17 or full.keys() & internal.keys():
        raise ValueError('Incomplete or duplicate tool bindings')
    core = deepcopy(full)
    replaced = set().union(*(_core_schema(row['parameters']) for row in core.values()))
    if replaced != CV_TYPES:
        raise ValueError('OpenCV schema coverage changed')
    return {'legacy.full': full, 'legacy.core': core, 'internal': internal}


def _read(name):
    return json.loads((OUTPUT / (name + '.json')).read_bytes())


def _restore_source():
    def original(row):
        return {k: v for k, v in row.items() if k != 'family'}

    internal = _read('internal')
    return {'legacy_full': [original(row) for row in _read('legacy.full').values()],
            'internal': {group: {k: original(v) for k, v in internal.items() if v['family'] == family}
                         for group, family in INTERNAL.items()}}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source', type=Path, nargs='?')
    parser.add_argument('--check', action='store_true')
    args = parser.parse_args()
    if not args.check and not args.source:
        parser.error('Provide extracted_schemas.json to regenerate the manifests')
    source = json.loads(args.source.read_bytes()) if args.source else _restore_source()
    manifests = compile_manifests(source)
    if not args.check:
        OUTPUT.mkdir(exist_ok=True)
    for name, rows in manifests.items():
        path = OUTPUT / (name + '.json')
        data = _encode(rows) + b'\n'
        if args.check:
            if path.read_bytes() != data:
                raise SystemExit(f'Stale tool manifest: {path.name}')
        else:
            path.write_bytes(data)
        print(path.name, len(rows), sha256(data).hexdigest())


if __name__ == '__main__':
    main()
