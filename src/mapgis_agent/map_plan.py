"""Compatibility surface for typed MapPlan v1 plans and resumable CAS transactions."""
from __future__ import annotations

from .core import Bridge
from .crs_contract import read_crs_sidecar, sidecar_path
from .drc import check_frame_values, check_frames, frame_unit, normalize_unit, parse_crs, read_layer
from .foundation import BridgeError, file_sha256, sha
from .object_store import ContentAddressedStore
from .plan.cache import compute_cache_key
from .plan.engine import PlanEngine as _PlanEngine
from .plan.files import _basename, _digest, _members, _read_json, _write_json, strict_json_text as json_text
from .plan.graph import _ordered, _topological_levels, _worker_count
from .plan.journal import _append_journal, _journal_path, _plan_lock
from .plan.models import (
    BACKEND_VERSION, BUILTINS, BUILTIN_OUTPUTS, VECTORS, VERSION, Bounds, Digest, Identity,
    MapPlan, NodeContext, PlanEffect, PlanInput, PlanNode, ResolvedInput, _Model, parse_spec,
)
from .response_codec import compact_json_bytes


class MapPlanEngine(_PlanEngine):
    """Use a project's epoch and a separate per-plan journal and immutable object store."""

    def __init__(self, root, *, backend_version=BACKEND_VERSION, operation_runner=None):
        # Resolve the facade hook at each append, even for engines created before fault injection.
        super().__init__(root, backend_version=backend_version, operation_runner=operation_runner,
                         append_journal=lambda folder, entry: _append_journal(folder, entry))


def plan(spec, *, root='.'):
    return MapPlanEngine(root).plan(spec)


def diff(current_spec, previous_state_or_spec, *, root='.'):
    return MapPlanEngine(root).diff(current_spec, previous_state_or_spec)


def apply(spec, *, root='.', executor=None, fault_inject_node=None, expected_epoch=None,
          max_workers: int | None = None):
    return MapPlanEngine(root).apply(spec, executor=executor, fault_inject_node=fault_inject_node,
                                    expected_epoch=expected_epoch, max_workers=max_workers)


def resume(plan_id, *, root='.', executor=None, expected_epoch=None, max_workers: int | None = None):
    return MapPlanEngine(root).resume(plan_id, executor=executor, expected_epoch=expected_epoch,
                                     max_workers=max_workers)


def import_mpj(mpj_path, *, root='.'):
    return MapPlanEngine(root).import_mpj(mpj_path)
