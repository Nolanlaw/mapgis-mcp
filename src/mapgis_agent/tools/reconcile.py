"""Dispatch saved receipts using a fixed allowlist of recovery handlers."""
from importlib import import_module
import json


_HANDLERS = {
    'volume.plot': ('volume_plot', 'reconcile_volume_plot'),
    'volume.scatter.import': ('volume', 'reconcile_volume'),
    'volume.grid': ('volume', 'reconcile_volume'),
    'volume.slice': ('volume', 'reconcile_volume'),
    'terrain.native_idw': ('native_terrain', 'reconcile_native_idw'),
    'terrain.native_tin': ('native_tin', 'reconcile_native_tin'),
    'terrain.tin_edit': ('native_tin', 'reconcile_native_tin'),
    'terrain.viewshed': ('visibility', 'reconcile_viewshed'),
    'terrain.hydrology': ('hydrology', 'reconcile_hydrology'),
    'native.scene.tin.create': ('tin_scene', 'reconcile_native_tin_scene'),
    'native.scene.tin.render': ('tin_scene', 'reconcile_native_tin_scene'),
    'native.scene.tin.flight': ('tin_scene', 'reconcile_native_tin_scene'),
    'native.scene.create': ('native_scene', 'reconcile_native_scene'),
    'native.scene.render': ('native_scene', 'reconcile_native_scene'),
    'native.scene.flight': ('native_scene', 'reconcile_native_scene'),
    'native.msd.create': ('native_msd', 'reconcile_native_msd'),
    'native.msd.edit': ('native_msd', 'reconcile_native_msd'),
    'native.subset': ('native_com', 'reconcile_native_subset'),
    'native.append': ('native_append', 'reconcile_native_append'),
    'native.project.parameters': ('native_project_parameters', 'reconcile_project_parameters'),
    'native.legend': ('native_legend', 'reconcile_native_legend'),
    'geology.borehole_chart': ('borehole_charts', 'reconcile_borehole_chart'),
    'native.project.plot': ('native_project', 'reconcile_project_plot'),
    'cartography.map_series': ('map_series', 'reconcile_map_series'),
    'plot.export': ('plot_export', 'reconcile_plot_export'),
}


def register(runtime, tool):
    @tool
    def mapgis_reconcile_artifact(request_id: str) -> dict:
        bridge = runtime.bridge
        with bridge.connect() as db:
            row = db.execute('SELECT receipt FROM commands WHERE id=?', (request_id,)).fetchone()
        kind = json.loads(row['receipt']).get('artifact_type') if row else None
        module, name = _HANDLERS.get(kind, ('artifacts', 'reconcile_bundle'))
        handler = getattr(import_module('..' + module, __package__), name)
        return handler(bridge, request_id)
