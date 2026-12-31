"""Public compatibility surface for saved-layer DRC and LVS checks."""
from __future__ import annotations

from .audit.layers import Layer, read_layer
from .audit.cache import (
    _DRC_BUDGET, _DRC_LABEL_CACHE, _DRC_LAYER_CACHE, _DRC_LEGEND_CACHE, _DRC_LOCK,
    _cached, _remember, clear_drc_cache,
)
from .audit.frames import check_frame_values, check_frames, false_easting, frame_unit, normalize_unit, parse_crs
from .audit.lvs import _lvs
from .audit.merge import _audit_layer, _audit_key
from .audit.rules import CODE_FIELDS, COLOR_FIELDS, LVS_FIELDS, RULES_FILE
from .audit.runner import run_drc_audit as _run
from .foundation import BridgeError, scalar, sha
from .snapshot import ImmutableNativeSnapshot, read_snapshot
from .topology import WPDependencyGraph, build_wp_dependency_graph, validate_wp_topology_incremental


def run_drc_audit(files, reference_crs=None, *, label_files=None, before_files=None,
                  legend_items=None, slib_path=None, exceptions=None, rules_path=None,
                  dangle_tolerance=0.0, sliver_area_threshold=1.0, sliver_compactness=.1,
                  overlap_tolerance=0.0, area_tolerance=.001, record_tolerance=0,
                  attribute_tolerance=.01, unit=None, scale=None, root=None,
                  enforce_frames=False,
                  incremental: bool = False,
                  changed_record_ids: dict[str, list[int]] | None = None,
                  summary_only: bool = False,
                  violation_offset: int = 0,
                  violation_limit: int | None = None):
    """Audit ordered saved layers. Geometry, locations and tolerances use source map units."""
    # Resolve the public hooks for each call, including incremental baselines.
    return _run(files, reference_crs, label_files=label_files, before_files=before_files,
                legend_items=legend_items, slib_path=slib_path, exceptions=exceptions, rules_path=rules_path,
                params=(dangle_tolerance, sliver_area_threshold, sliver_compactness, overlap_tolerance),
                tolerances=(area_tolerance, record_tolerance, attribute_tolerance), unit=unit, scale=scale,
                root=root, enforce_frames=enforce_frames, incremental=incremental,
                changed_record_ids=changed_record_ids, page=(summary_only, violation_offset, violation_limit),
                read_layer=read_layer, audit_layer=_audit_layer)


def run_drc_audit_incremental(files, reference_crs=None, *, before_files=None, **kwargs):
    """Audit a new version against the ordered original saved layers."""
    if before_files is None and isinstance(reference_crs, (list, tuple)):
        before_files, reference_crs = reference_crs, None
    kwargs['incremental'] = True
    return run_drc_audit(files, reference_crs, before_files=before_files, **kwargs)
