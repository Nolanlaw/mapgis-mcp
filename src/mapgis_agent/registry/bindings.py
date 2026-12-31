"""Bind a single family of typed handlers to one project's shared state."""
from __future__ import annotations

from importlib import import_module
from pathlib import Path
from threading import RLock

from mcp.server.fastmcp.tools.base import Tool
from mcp.types import ToolAnnotations

from .schemas import tool_spec


class ToolContext:
    def __init__(self, root, bridge=None, workspaces=None):
        self.root = Path(root).resolve()
        self._bridge = bridge
        self._workspaces = workspaces
        self._projects = self._raster = None
        self.legacy = None
        self._lock = RLock()

    @property
    def bridge(self):
        with self._lock:
            if self._bridge is None:
                from ..core import Bridge
                self._bridge = Bridge(self.root)
            return self._bridge

    @property
    def workspaces(self):
        with self._lock:
            if self._workspaces is None:
                from ..workspace import NativeWorkspaces
                self._workspaces = NativeWorkspaces(self.bridge)
            return self._workspaces

    @property
    def projects(self):
        with self._lock:
            if self._projects is None:
                from ..project_workspace import ProjectWorkspaces
                self._projects = ProjectWorkspaces(self.bridge, self.workspaces)
            return self._projects

    @property
    def raster(self):
        with self._lock:
            if self._raster is None:
                from ..raster import RasterWorkspace
                self._raster = RasterWorkspace(self.root)
            return self._raster


def bind_family(family: str, runtime: ToolContext) -> dict[str, Tool]:
    """Only the frozen manifest can select modules or supply tool permissions."""
    tools = {}

    def add(fn):
        name = fn.__name__
        spec = tool_spec(name)
        if not spec or spec['family'] != family or name in tools:
            raise RuntimeError(f'Invalid binding for {family}.{name}')
        tool = Tool.from_function(fn, description=spec['description'],
                                  annotations=ToolAnnotations(**spec['annotations']))
        if tool.parameters != spec['parameters'] or tool.is_async != spec['is_async']:
            raise RuntimeError(f'Handler and schema manifest disagree for {name}')
        tools[name] = tool
        return fn

    module = import_module(f'..tools.{family}', __package__)
    module.register(runtime, add)
    return tools
