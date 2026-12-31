"""Traverse private block instances and compose clipped paper views."""

import math
from collections import Counter

import ezdxf
from ezdxf import transform as cad_transform
from ezdxf.math import Matrix44
from ezdxf.path import make_path
from ezdxf.xclip import XClip
from shapely.geometry import Polygon

from ..cad_text import TEXT_TYPES, load_fonts, outline_entities
from ..foundation import BridgeError
from .geometry import _path_points, _points
from .models import KINDS


def _layout(doc, name):
    try:
        layout = doc.layouts.get(name)
    except KeyError as exc:
        raise BridgeError('DXF_LAYOUT: select an existing exact layout name') from exc
    if len(layout) > 200000:
        raise BridgeError('DXF_ENTITY_LIMIT: selected layout exceeds200000rootentities')
    return layout


def _layout_entities(layout, p):
    """Root-layer selection, raw block traversal and copied leaf transforms.

    Compose matrices before transforming leaves so that a nested INSERT need
    not represent a sheared coordinate system and layer0 inheritance is kept.
    This avoids the silent-skipping and nested-context loss of generic explode.
    """
    traversal = _LayoutTraversal(layout, p)
    return traversal.stream(layout), traversal.stats


class _LayoutTraversal:
    """Per-import counters and resources shared by the lazy block and viewport walks."""

    def __init__(self, layout, p):
        self.p = p
        self.doc = layout.doc
        self.fonts = load_fonts(p.font_bindings) if p.text_mode == 'outline' else None
        self.text_budget = [0]
        self.emitted = 0
        self.root_counts = Counter()
        self.excluded = Counter()
        self.clipping = {
            'active_block_clips': 0,
            'disabled_block_clips': 0,
            'fully_clipped_entities': 0,
            'hidden_entities': 0,
            'split_entities': 0,
            'discarded_lower_dimension_parts': 0,
            'viewports': [],
        }
        self.stats = {
            'root_entities': self.root_counts,
            'excluded_nonselected_block_entities': self.excluded,
            'expanded_entities': 0,
            'clipping': self.clipping,
        }

    def visible(self, entity, layer, frozen):
        if frozen is None:
            return True
        try:
            entry = self.doc.layers.get(layer)
        except ezdxf.DXFTableEntryError:
            entry = None
        hidden = (
            entity.dxf.get('invisible', 0)
            or layer.casefold() in frozen
            or entry is not None
            and (entry.is_off() or entry.is_frozen() or not entry.dxf.get('plot', 1))
        )
        if hidden:
            self.clipping['hidden_entities'] += 1
        return not hidden

    def block_clip(self, reference, matrix, inherited):
        xclip = XClip(reference)
        if not xclip.has_clipping_path:
            return inherited
        if not xclip.is_clipping_enabled:
            self.clipping['disabled_block_clips'] += 1
            return inherited
        if not self.p.apply_block_clipping:
            raise BridgeError('DXF_XCLIP: explicitly request apply_block_clipping=true')
        spatial = xclip.get_spatial_filter()
        dxf = spatial.dxf
        if (
            dxf.has_front_clipping_plane
            or dxf.has_back_clipping_plane
            or tuple(dxf.origin) != (0.0, 0.0, 0.0)
            or tuple(dxf.extrusion) != (0.0, 0.0, 1.0)
            or tuple(spatial.transform_matrix) != tuple(Matrix44())
        ):
            raise BridgeError(
                'DXF_XCLIP_PROFILE: depth/OCS/additional filter transformations require separately verified boundary decoding'
            )
        path = xclip.get_block_clipping_path()
        if path.is_inverted_clip:
            raise BridgeError(
                'DXF_XCLIP_INVERTED: original inverted-boundary semantics need separate verified input'
            )
        polygon = _clip_polygon(_points(matrix.transform_vertices(path.vertices)))
        self.clipping['active_block_clips'] += 1
        return polygon if inherited is None else inherited.intersection(polygon)

    def preflight(self, reference, stack=()):
        name = reference.dxf.name.casefold()
        if name in stack:
            raise BridgeError('DXF_BLOCK_CYCLE: recursive block references are not expanded')
        if len(stack) >= self.p.max_block_depth:
            raise BridgeError('DXF_BLOCK_DEPTH')
        block = reference.block()
        if block is None:
            raise BridgeError('DXF_BLOCK_MISSING: ' + reference.dxf.name)
        if block.block.dxf.flags & 12:
            raise BridgeError(
                'DXF_XREF: external block references require a separate verified materialization'
            )
        xclip = XClip(reference)
        if xclip.has_clipping_path and xclip.is_clipping_enabled and not self.p.apply_block_clipping:
            raise BridgeError('DXF_XCLIP: an active block clipping path must not be silently ignored')
        count = 0
        for entity in block:
            count += self.preflight(entity, stack + (name,)) if entity.dxftype() == 'INSERT' else 1
            if count * reference.mcount > self.p.max_expanded_entities:
                raise BridgeError('DXF_EXPANDED_ENTITY_LIMIT')
        return count * reference.mcount

    def count_emitted(self):
        self.emitted += 1
        if self.emitted > self.p.max_expanded_entities:
            raise BridgeError('DXF_EXPANDED_ENTITY_LIMIT')
        self.stats['expanded_entities'] = self.emitted

    def leaf(
        self,
        entity,
        matrix,
        effective_layer,
        root_handle,
        path,
        clip=None,
        context=None,
        frozen=None,
        source_handle=None,
    ):
        if not self.visible(entity, effective_layer, frozen):
            return
        kind = entity.dxftype()
        if self.p.text_mode == 'outline' and kind in TEXT_TYPES:
            if kind == 'ATTDEF' and not entity.is_const:
                self.excluded[kind] += 1
                return
            if kind in {'ATTRIB', 'ATTDEF'} and entity.is_invisible:
                self.excluded[kind] += 1
                return
            for part, (converted, details) in enumerate(
                outline_entities(entity, matrix, self.p.kind, self.fonts, self.p.curve_tolerance, self.text_budget)
            ):
                self.count_emitted()
                yield (
                    converted,
                    {
                        'root_handle': root_handle,
                        'origin_handle': source_handle or entity.dxf.handle,
                        'virtual_key': '/'.join(path) + f':text{part}',
                        'effective_layer': effective_layer,
                        'source_type': kind,
                        **(context or {}),
                        **details,
                    },
                    clip,
                )
            return
        if kind == 'ATTDEF':
            if self.p.kind == 'point':
                raise BridgeError(
                    'DXF_BLOCK_ATTRIBUTES: constant/variable attribute definitions require an explicit text workflow'
                )
            self.excluded[kind] += 1
            return
        if kind not in KINDS:
            raise BridgeError('DXF_UNSUPPORTED_ENTITY: ' + kind + ' in selected block/layout')
        if KINDS[kind] != self.p.kind:
            self.excluded[kind] += 1
            return
        if kind in {'TEXT', 'MTEXT'}:
            a = matrix.transform_direction((1, 0, 0))
            b = matrix.transform_direction((0, 1, 0))
            if (
                not math.isclose(a.magnitude, b.magnitude, rel_tol=1e-12, abs_tol=0)
                or abs(a.dot(b)) > a.magnitude * b.magnitude * 1e-12
                or a.x * b.y - a.y * b.x < 0
            ):
                raise BridgeError(
                    'DXF_BLOCK_TEXT_TRANSFORM: nonuniform/sheared/mirrored text needs an explicit verified outline/native text conversion'
                )
        log, entities = cad_transform.copies([entity], matrix)
        if len(log) or not entities:
            raise BridgeError('DXF_BLOCK_TRANSFORM: ' + '; '.join(log.messages()))
        for part, converted in enumerate(entities):
            self.count_emitted()
            yield (
                converted,
                {
                    'root_handle': root_handle,
                    'origin_handle': entity.dxf.handle,
                    'virtual_key': '/'.join(path) + (f':part{part}' if len(entities) > 1 else ''),
                    'effective_layer': effective_layer,
                    'source_type': kind,
                    **(context or {}),
                },
                clip,
            )

    def walk(
        self, reference, parent, inherited_layer, root_handle, path, stack=(), clip=None, context=None, frozen=None
    ):
        if not self.visible(reference, inherited_layer, frozen):
            return
        block = reference.block()
        name = reference.dxf.name.casefold()
        if name in stack:
            raise BridgeError('DXF_BLOCK_CYCLE')
        instances = reference.multi_insert() if reference.mcount > 1 else [reference]
        for cell, instance in enumerate(instances):
            current = Matrix44.chain(instance.matrix44(), parent)
            instance_path = path + (f'{reference.dxf.handle}:cell{cell}',)
            current_clip = self.block_clip(instance, current, clip)
            attached_tags = {attribute.dxf.tag.casefold() for attribute in instance.attribs}
            for entity in block:
                layer = entity.dxf.layer if entity.dxf.layer != '0' else inherited_layer
                if (
                    self.p.text_mode == 'outline'
                    and entity.dxftype() == 'ATTDEF'
                    and entity.dxf.tag.casefold() in attached_tags
                ):
                    self.excluded['ATTDEF_replaced_by_attached_value'] += 1
                    continue
                if entity.dxftype() == 'INSERT':
                    yield from self.walk(
                        entity,
                        current,
                        layer,
                        root_handle,
                        instance_path,
                        stack + (name,),
                        current_clip,
                        context,
                        frozen,
                    )
                else:
                    yield from self.leaf(
                        entity,
                        current,
                        layer,
                        root_handle,
                        instance_path + (entity.dxf.handle,),
                        current_clip,
                        context,
                        frozen,
                    )
            if instance.attribs:
                if self.p.text_mode == 'outline':
                    for index, attribute in enumerate(instance.attribs):
                        source = reference.attribs[index]
                        layer = attribute.dxf.layer if attribute.dxf.layer != '0' else inherited_layer
                        # Attached ATTRIB positions are already in the owning layout,
                        # unlike the block-local ATTDEF; apply only the parent matrix.
                        yield from self.leaf(
                            attribute,
                            parent,
                            layer,
                            root_handle,
                            instance_path + (f'ATTRIB:{source.dxf.handle}',),
                            current_clip,
                            context,
                            frozen,
                            source.dxf.handle,
                        )
                else:
                    if self.p.kind == 'point':
                        raise BridgeError(
                            'DXF_BLOCK_ATTRIBUTES: attached attribute text requires an explicit verified text workflow'
                        )
                    self.excluded['ATTRIB'] += len(instance.attribs)

    def stream(self, layout):
        planned = 0
        layers = set(self.p.layers)
        model_layers = set(self.p.viewport_model_layers or ())
        for entity in layout:
            if entity.dxf.layer not in layers:
                continue
            kind = entity.dxftype()
            self.root_counts[kind] += 1
            if kind == 'VIEWPORT' and self.p.compose_viewports:
                if entity.dxf.id == 1 or entity.dxf.status == 0 or entity.dxf.flags & 131072:
                    self.clipping['viewports'].append(
                        {'handle': entity.dxf.handle, 'status': 'OFF_OR_PAPER_SYSTEM_VIEWPORT'}
                    )
                    continue
                matrix, clip, description = _viewport_projection(entity, self.p.curve_tolerance)
                self.clipping['viewports'].append(description)
                frozen = {s.casefold() for s in entity.frozen_layers}
                if not self.visible(entity, entity.dxf.layer, frozen):
                    continue
                for model in self.doc.modelspace():
                    if model.dxf.layer not in model_layers:
                        continue
                    if not self.visible(model, model.dxf.layer, frozen):
                        continue
                    context = {'viewport_handle': entity.dxf.handle}
                    prefix = ('viewport:' + entity.dxf.handle,)
                    if model.dxftype() == 'INSERT' and self.p.expand_blocks:
                        planned += self.preflight(model)
                        if planned > self.p.max_expanded_entities:
                            raise BridgeError('DXF_EXPANDED_ENTITY_LIMIT')
                        yield from self.walk(
                            model,
                            matrix,
                            model.dxf.layer,
                            model.dxf.handle,
                            prefix,
                            clip=clip,
                            context=context,
                            frozen=frozen,
                        )
                    else:
                        yield from self.leaf(
                            model,
                            matrix,
                            model.dxf.layer,
                            model.dxf.handle,
                            prefix + (model.dxf.handle,),
                            clip,
                            context,
                            frozen,
                        )
                continue
            if kind == 'INSERT' and self.p.expand_blocks:
                planned += self.preflight(entity)
                if planned > self.p.max_expanded_entities:
                    raise BridgeError('DXF_EXPANDED_ENTITY_LIMIT')
                yield from self.walk(entity, Matrix44(), entity.dxf.layer, entity.dxf.handle, ())
            elif kind in TEXT_TYPES and self.p.text_mode == 'outline':
                yield from self.leaf(entity, Matrix44(), entity.dxf.layer, entity.dxf.handle, (entity.dxf.handle,))
            else:
                yield entity, None, None


def _clip_polygon(points):
    polygon = Polygon(points)
    if polygon.is_empty or not polygon.is_valid or polygon.area <= 0:
        raise BridgeError('DXF_CLIP_BOUNDARY: a finite simple nonzero-area planar polygon is required')
    return polygon


def _viewport_projection(viewport, tolerance):
    """Top WCS view only; DXF12 is a DCS centre, DXF17 a WCS target."""
    dxf = viewport.dxf
    direction = tuple(dxf.view_direction_vector)
    target = tuple(dxf.view_target_point)
    values = (
        *direction,
        *target,
        *dxf.center,
        *dxf.view_center_point,
        dxf.width,
        dxf.height,
        dxf.view_height,
        dxf.view_twist_angle,
    )
    if (
        not all(math.isfinite(v) for v in values)
        or dxf.status < 0
        or dxf.flags & (1 | 2 | 4 | 8 | 16 | 2048)
        or dxf.get('render_mode', 0) != 0
        or direction[0] != 0
        or direction[1] != 0
        or direction[2] <= 0
        or target[2] != 0
        or dxf.center.z != 0
        or min(dxf.width, dxf.height, dxf.view_height) <= 0
    ):
        raise BridgeError(
            'DXF_VIEWPORT_PROFILE: only finite active top-WCS orthographic 2D views without depth clipping/rendering are verified'
        )
    polygon = _clip_polygon(_points(viewport.clipping_rect_corners()))
    if dxf.flags & 65536:
        boundary = viewport.doc.entitydb.get(dxf.get('clipping_boundary_handle', '0'))
        if boundary is None:
            raise BridgeError('DXF_VIEWPORT_CLIP: missing nonrectangular boundary')
        if boundary.dxf.owner != dxf.owner:
            raise BridgeError('DXF_VIEWPORT_CLIP: boundary must belong to the same paper layout')
        if boundary.dxftype() not in {'LWPOLYLINE', 'POLYLINE', 'CIRCLE', 'ELLIPSE', 'SPLINE'}:
            raise BridgeError('DXF_VIEWPORT_CLIP: unsupported boundary entity')
        path = make_path(boundary)
        points = _path_points(path, tolerance)
        if not path.is_closed:
            raise BridgeError('DXF_VIEWPORT_CLIP: boundary must be closed')
        polygon = _clip_polygon(points)
    return (
        viewport.get_transformation_matrix(),
        polygon,
        {
            'handle': dxf.handle,
            'status': 'COMPOSED_TOP_WCS_2D',
            'model_to_paper_scale': dxf.height / dxf.view_height,
            'twist_degrees': dxf.view_twist_angle,
            'view_center_DCS': list(dxf.view_center_point),
            'target_WCS': list(target),
            'clip_bounds': list(polygon.bounds),
            'frozen_layers': list(viewport.frozen_layers),
            'rendering': 'geometry and declared annotation only; CAD lineweights/fonts/viewport overrides not inferred',
        },
    )


def _clipped_parts(geometry, clip, kind, stats):
    if clip is None:
        return [geometry]
    clipped = geometry.intersection(clip)
    expected = {'point': 'Point', 'line': 'LineString', 'polygon': 'Polygon'}[kind]

    def parts(value):
        if value.is_empty:
            return []
        if value.geom_type == expected:
            return [value]
        if hasattr(value, 'geoms'):
            return [part for child in value.geoms for part in parts(child)]
        stats['discarded_lower_dimension_parts'] += 1
        return []

    result = parts(clipped)
    if not result:
        stats['fully_clipped_entities'] += 1
    elif len(result) > 1:
        stats['split_entities'] += 1
    return sorted(result, key=lambda g: (g.bounds, g.wkb_hex)) if len(result) > 1 else result
