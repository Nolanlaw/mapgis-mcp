"""Runtime and host observations."""
from pathlib import Path

from ..operations import find_operations
from ..registry.schemas import legacy_manifest


def register(runtime, tool):
    @tool
    async def mapgis_get_capabilities() -> dict:
        import psutil
        from ..environment import capabilities

        process = psutil.Process()
        return capabilities(runtime.root) | {'loaded_runtime': {
            'server_module': str(Path(__file__).resolve().parents[1] / 'server.py'),
            'pid': process.pid, 'process_start': process.create_time(),
            'tool_count': len(legacy_manifest()), 'operation_count': find_operations(runtime.root)['count'],
            'catalog_policy': 'descriptions frozen with the importing Python revision; schemas come from registered tools',
        }}

    @tool
    def mapgis_get_live_state(pid: int) -> dict:
        from ..native_state import live_state
        return live_state(runtime.root, pid)
