"""Validate contracts without constructing a tool runner or opening a project ledger."""
import math
import os

from ..crs_contract import sidecar_path
from ..drc import check_frame_values, check_frames, normalize_unit, parse_crs, read_layer
from ..foundation import BridgeError, file_sha256, sha
from ..operations import _BY_ID
from ..registry.schemas import registered_input_schemas
from .files import _basename
from .graph import _ordered
from .models import AUDIT_OPS, BUILTINS, BUILTIN_OUTPUTS, VECTORS


def _validate_node(node, nodes, crs):
    # The audit alias is an internal tool, outside the legacy input schema index.
    if (node.op not in BUILTINS and node.op not in AUDIT_OPS
            and node.op not in _BY_ID and node.op not in registered_input_schemas()):
        raise BridgeError(f'UNKNOWN_OPERATION: {node.op}')
    if node.op in {'mapgis_private_control', 'native.private_control', 'mapgis_get_live_state', 'native.live_state'}:
        raise BridgeError('PLAN_EFFECT: use an explicit native session outside the saved-file plan')
    for bounds in (node.effect.spatial_bounds, node.effect.refresh_region):
        if isinstance(bounds, tuple):
            check_frame_values(crs, bounds)
    files = {item.source_file for item in node.inputs if item.source_file is not None}
    if set(node.effect.read_files) - files:
        raise BridgeError('PLAN_UNBOUND_READ: bind each read_file as a hashed input')
    for item in node.inputs:
        if item.from_node and (declared := BUILTIN_OUTPUTS.get(nodes[item.from_node].op)):
            if item.output_key not in declared:
                raise BridgeError(f'PLAN_OUTPUT_KEY: {item.from_node}.{item.output_key} is not declared')


def _bind_source(source, expected, crs, spec):
    digest = file_sha256(source)
    if digest != expected:
        raise BridgeError('STALE_SOURCE: a source does not match its plan fingerprint')
    obj = {'sha256': digest, 'bytes': source.stat().st_size,
           'name': _basename(source.name), 'path': str(source)}
    if source.suffix.lower() in VECTORS:
        layer = read_layer({'file': str(source), 'expected_sha256': digest})
        check_frames(crs, layer.crs)
        check_frame_values(crs, layer.reader.bbox if layer.geometries else None, spec.unit)
        if layer.scale is not None and not math.isclose(layer.scale, spec.scale):
            raise BridgeError('AUDIT_CRS_MISMATCH: plan scale differs from the saved source')
        sc = sidecar_path(source)
        raw = getattr(layer.reader, '_bridge_sidecar_bytes', None)
        if os.path.lexists(sc):
            sidecar_sha = sha(raw) if raw is not None else None
            if sidecar_sha is None or sc.resolve() != sc or not sc.is_file() or file_sha256(sc) != sidecar_sha:
                raise BridgeError('STALE_SOURCE: CRS sidecar changed during validation')
            obj['sidecar'] = {'name': _basename(sc.name), 'sha256': sidecar_sha,
                              'bytes': sc.stat().st_size, 'path': str(sc)}
        elif raw is not None:
            raise BridgeError('STALE_SOURCE: CRS sidecar disappeared during validation')
    return obj


def validate(root, spec, *, check_sources):
    ordered = _ordered(spec)
    crs = parse_crs(spec.crs)
    if not normalize_unit(spec.unit):
        raise BridgeError('AUDIT_CRS_MISMATCH: empty unit')
    check_frame_values(crs, unit=spec.unit)
    sources = {}
    nodes = {node.id: node for node in ordered}
    for node in ordered:
        _validate_node(node, nodes, crs)
        if not check_sources:
            continue
        for item in node.inputs:
            if not item.source_file:
                continue
            source = (root / item.source_file).resolve(strict=True)
            prior = sources.get(item.source_file)
            if prior is not None and prior['sha256'] != item.expected_sha256:
                raise BridgeError('STALE_SOURCE: one path has inconsistent plan bindings')
            if prior is not None:
                continue
            sources[item.source_file] = _bind_source(source, item.expected_sha256, crs, spec)
    return ordered, sources
