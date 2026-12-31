"""Immutable native values shared by complete and sparse reads."""
from __future__ import annotations

import copy
from dataclasses import dataclass, field
import math
import os
from pathlib import Path
import struct
from threading import RLock
from types import MappingProxyType

import numpy as np
import pandas as pd
import shapely

from ..foundation import safe_scalar, scalar, sha
from .crs_sidecar import validate_declared_crs_compatibility
from .native import annotation_text, native_ids

_PARAMS = ('point_params', 'line_params', 'polygon_params')


def _copy_reader(reader):
    view = copy.copy(reader)
    view.geom = list(reader.geom)
    view.fields = list(reader.fields)
    view.bbox = np.array(reader.bbox, copy=True)
    for name in ('data', *_PARAMS):
        frame = getattr(reader, name)
        setattr(view, name, frame.copy(deep=True))
    if hasattr(reader, '_bridge_physical_ids'):
        view._bridge_physical_ids = list(reader._bridge_physical_ids)
    for name in ('_polygon_active_ids', '_raw_sections',
                 '_field_meta', 'mapgis_crs_contract'):
        if hasattr(reader, name):
            setattr(view, name, copy.deepcopy(getattr(reader, name)))
    if 'geodataframe' in vars(reader):
        view.geodataframe = reader.geodataframe.copy(deep=True)
        if hasattr(view, '_field_meta'):
            view.geodataframe.attrs['mapgis_field_meta'] = view._field_meta
    return view


@dataclass(frozen=True, slots=True)
class _FrameView:
    """Read-only table surface backed by frozen blocks and isolated indexers."""
    _frame: pd.DataFrame

    def __len__(self):
        return len(self._frame)

    def __contains__(self, name):
        return name in self._frame

    def __iter__(self):
        return iter(self._frame)

    def __getitem__(self, key):
        return self._frame[key]

    def __getattr__(self, name):
        # Never bind a method or mutable indexer to the stored DataFrame.
        if name.startswith('_'):
            raise AttributeError(name)
        return getattr(self._frame.copy(deep=False), name)


@dataclass(frozen=True, slots=True)
class _ReaderView:
    _snapshot: ImmutableNativeSnapshot

    def __len__(self):
        return len(self._snapshot.ids)

    def __getattr__(self, name):
        snapshot = self._snapshot
        if name in ('data', *_PARAMS):
            return _FrameView(getattr(snapshot._reader, name))
        if name in ('fields', 'bbox', 'crs', 'effective_crs', 'geodataframe'):
            return getattr(snapshot, name)
        if name == 'shapeType':
            return snapshot.shape_type
        if name == 'geom':
            return snapshot.geometries
        if name == '_bridge_physical_ids':
            return snapshot.ids
        if name == '_polygon_active_ids':
            return snapshot.ids if snapshot.shape_type == 'POLYGON' else ()
        if name == '_bridge_sidecar_bytes':
            return snapshot.sidecar_bytes
        if name == 'mapgis_crs_contract' and snapshot._contract is not None:
            return snapshot.crs_contract
        raise AttributeError(name)


def _lazy(func):
    """Publish each derived column set atomically, including on concurrent first use."""
    key = func.__name__

    @property
    def get(self):
        if key not in self._memo:
            with self._lock:
                if key not in self._memo:
                    self._memo[key] = func(self)
        return self._memo[key]
    return get


def _columns(frame, convert):
    # The common dtype of a row matters for legacy JSON and provenance hashes.
    # Transpose only after Pandas has chosen that dtype (int + float -> float).
    return MappingProxyType({str(k): tuple(map(convert, values.tolist()))
                             for k, values in zip(frame.columns, frame.to_numpy().T)})


@dataclass(frozen=True, slots=True, eq=False)
class ImmutableNativeSnapshot:
    path: Path
    blob: bytes = field(repr=False)
    blob_sha256: str
    sidecar_bytes: bytes | None = field(repr=False)
    sidecar_sha256: str | None
    sections: tuple[tuple[int, int], ...]
    shape_type: str
    ids: tuple[int, ...]
    id_to_row: MappingProxyType[int, int] = field(repr=False)
    geometries: tuple = field(repr=False)
    bbox: tuple[float, float, float, float]
    fields: tuple
    crs: object
    effective_crs: object
    scale: float | None
    estimated_bytes: int
    attr_columns: tuple[str, ...]
    _reader: object = field(repr=False)
    _contract: dict | None = field(repr=False)
    _memo: dict = field(default_factory=dict, repr=False)
    _lock: RLock = field(default_factory=RLock, repr=False)

    @property
    def crs_contract(self) -> dict | None:
        return copy.deepcopy(self._contract)

    @_lazy
    def geom_array(self):
        arr = np.asarray(self.geometries, dtype=object)
        arr.flags.writeable = False
        return arr.view()

    @_lazy
    def _attribute_arrays(self):
        # Preserve column dtypes for comparisons and SQL, independent of
        # the homogeneous row representation required for legacy JSON.
        arrays = tuple(col.to_numpy(copy=False) for _, col in self._reader.data.items())
        for arr in arrays:
            arr.flags.writeable = False
        return arrays

    @_lazy
    def attr_columns_data(self) -> MappingProxyType[str, tuple]:
        return _columns(self._reader.data, scalar)

    @_lazy
    def _safe_columns(self):
        return _columns(self._reader.data, safe_scalar)

    def row_attributes(self, row_idx, fields=None, safe=False):
        columns = self._safe_columns if safe else self.attr_columns_data
        return {k: columns[k][row_idx] for k in (self.attr_columns if fields is None else fields)}

    def batch_attributes(self, indices, fields=None, safe=False):
        columns = self._safe_columns if safe else self.attr_columns_data
        selected = [(k, columns[k]) for k in (self.attr_columns if fields is None else fields)]
        return [{k: values[i] for k, values in selected} for i in indices]

    @_lazy
    def _style_columns(self):
        params = next((p for name in _PARAMS if not (p := getattr(self._reader, name)).empty), None)
        return _columns(params, safe_scalar) if params is not None else MappingProxyType({})

    @_lazy
    def _point_fields(self):
        from ..point_primitives import style_fields
        columns = self._style_columns
        result = {}
        for kind in set(columns.get('point_type', ())):
            row = pd.Series({'point_type': kind}, index=list(columns))
            allowed = style_fields(row)
            result[kind] = tuple(k for k in columns if k in allowed)
        return result

    def row_style(self, row_idx):
        columns = self._style_columns
        if not columns or row_idx >= len(next(iter(columns.values()))):
            return {}
        if self.shape_type != 'POINT':
            return {k: col[row_idx] for k, col in columns.items()}
        kind = columns['point_type'][row_idx]
        style = {k: columns[k][row_idx] for k in self._point_fields[kind]}
        if kind in (2, 3):
            for key in ('point_type', 'color', 'layer', 'border_color', 'filled'):
                if style.get(key) is not None:
                    style[key] = int(style[key])
        return style

    def batch_styles(self, indices):
        # FeatureCollection styles omit nulls. Record comparison keeps the
        # presence of a null field distinct from an absent field.
        return [{k: v for k, v in self.row_style(i).items() if v is not None} for i in indices]

    def inspect_style(self, row_idx):
        return {k: col[row_idx] for k, col in self._style_columns.items()}

    def annotation_text(self, rid):
        if self.shape_type != 'POINT' or rid not in self.id_to_row:
            return None
        with self._lock:
            texts = self._memo.setdefault('texts', {})
            if rid not in texts:
                texts[rid] = annotation_text(self.blob, self.sections, rid)
            return texts[rid]

    @_lazy
    def _texts(self):
        return MappingProxyType({rid: self.annotation_text(rid) for rid in self.ids}
                                if self.shape_type == 'POINT' else {})

    def all_annotation_texts(self):
        return self._texts

    @_lazy
    def wkb_tuple(self):
        return tuple(shapely.to_wkb(self.geom_array))

    def row_wkb(self, row_idx):
        return self.wkb_tuple[row_idx]

    @property
    def geodataframe(self):
        with self._lock:
            # GeoPandas extension arrays support direct mutation outside
            # pandas' copy-on-write machinery. Only an explicit GDF request
            # receives a detached spatial frame.
            return self._reader.geodataframe.copy(deep=True)

    def clone_reader(self):
        with self._lock:
            return _copy_reader(self._reader)

    def readonly_reader_facade(self):
        return _ReaderView(self)


def _freeze_frame(frame):
    # A Series.array write bypasses pandas copy-on-write. Freeze each owned
    # NumPy block (including the backing array of pandas StringArray) before
    # creating any column views. Mutable Reader clones receive fresh blocks.
    for block in frame._mgr.blocks:
        values = block.values
        buffer = getattr(values, '_ndarray', values)
        if isinstance(buffer, np.ndarray):
            buffer.flags.writeable = False


def _snapshot(path, blob, reader, sections, raw, digest, side_digest):
    if raw is not None and reader.geom and hasattr(reader, "effective_crs"):
        validate_declared_crs_compatibility(reader.crs, reader.effective_crs, reader.bbox, allow_unknown=True)
    ids = tuple(native_ids(reader))
    index = {rid: row for row, rid in enumerate(ids)}
    geometries = tuple(reader.geom)
    scale = struct.unpack_from('<d', blob, 143)[0]
    frames = (reader.data, reader.point_params, reader.line_params, reader.polygon_params)
    for frame in frames:
        _freeze_frame(frame)
    size = len(blob) + len(raw or b'') + 160 * len(ids) + 24 * reader.data.size
    return ImmutableNativeSnapshot(
        path, blob, digest, raw, side_digest, tuple(map(tuple, sections)), reader.shapeType,
        ids, MappingProxyType(index), geometries, tuple(reader.bbox.tolist()),
        tuple(map(tuple, reader.fields)), reader.crs, getattr(reader, 'effective_crs', reader.crs),
        scale if math.isfinite(scale) and scale > 0 else None, int(size),
        tuple(map(str, reader.data.columns)), reader, getattr(reader, 'mapgis_crs_contract', None))


def snapshot_from_parsed(path, blob, reader, sections, *, sidecar_bytes=None):
    """Adopt parsed native data without reopening the file or aliasing mutable input."""
    resolved = Path(path).resolve()
    if isinstance(reader, _ReaderView):
        source = reader._snapshot
        if (source.path == resolved and source.blob == blob and source.sections == tuple(sections)
                and (sidecar_bytes is None or source.sidecar_bytes == sidecar_bytes)):
            return source
        reader = source._reader
    owned = _copy_reader(reader)
    owned._filepath = os.fspath(resolved)
    raw = sidecar_bytes if sidecar_bytes is not None else getattr(reader, '_bridge_sidecar_bytes', None)
    if raw is not None:
        raw = owned._bridge_sidecar_bytes = bytes(raw)
    return _snapshot(resolved, bytes(blob), owned, sections, raw, sha(blob), sha(raw) if raw is not None else None)
