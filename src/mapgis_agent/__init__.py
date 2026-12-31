"""MapGIS 6.7 native-file bridge. Desktop selection is a separate capability."""
import os as _os
import sys as _sys

from ._version import __version__

__all__ = ["MapGISClient", "Workspace", "MapPlan", "MapGISConfig", "__version__"]


def __getattr__(name):
    if name in __all__ and name != "__version__":
        from . import sdk

        return getattr(sdk, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


# Wheels carry the patched MapGIS reader and writer. Prefer it over the PyPI build,
# which loses some coincident regions (see vendor/mapgis2shp/AGENT_PATCH.md).
_patched = _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "_patched")
if _os.path.isdir(_patched) and _patched not in _sys.path:
    _sys.path.insert(0, _patched)


def _mcp_main(*, default_root=None):
    """Protect the protocol descriptor before loading the server and native libraries."""
    from .transport.bootstrap import run_with_stdio_guard

    def start_server(**kwargs):
        from .server import main

        return main(**kwargs)

    return run_with_stdio_guard(start_server, default_root=default_root)
