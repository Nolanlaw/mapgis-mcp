"""Orchestrate full and incremental checks without changing ordering or pagination."""
from collections import Counter
import json
import math
from pathlib import Path

import numpy as np

from ..foundation import BridgeError
from .accounting import _account
from .cache import _DRC_LAYER_CACHE, _cached, audit_generation
from .changes import _changes
from .frames import check_frame_values, check_frames, false_easting, frame_unit, parse_crs
from .labels import _label_findings
from .layers import _coords, _finding
from .lvs import _legend_sources, _lvs
from .merge import _audit_key, _public_findings
from .rules import _stock_rules


def _validate(files, incremental, changed_record_ids, scale, tolerances, summary_only, violation_offset, violation_limit):
    if type(summary_only) is not bool or type(incremental) is not bool:
        raise BridgeError('INVALID_TOOL_ARGUMENTS: summary_only and incremental must be boolean')
    if type(violation_offset) is not int or violation_offset < 0:
        raise BridgeError('INVALID_TOOL_ARGUMENTS: violation_offset must be a nonnegative integer')
    if violation_limit is not None and (type(violation_limit) is not int or violation_limit < 0):
        raise BridgeError('INVALID_TOOL_ARGUMENTS: violation_limit must be a nonnegative integer or None')
    if changed_record_ids is not None and (not isinstance(changed_record_ids, dict) or any(
            not isinstance(k, str) or not isinstance(v, list) or any(type(r) is not int or r < 1 for r in v)
            for k, v in changed_record_ids.items())):
        raise BridgeError('INVALID_TOOL_ARGUMENTS: changed_record_ids must map files to physical IDs')
    if not files:
        raise BridgeError('INVALID_TOOL_ARGUMENTS: at least one map layer is required')
    for value in tolerances:
        if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
            raise BridgeError('INVALID_TOOL_ARGUMENTS: finite nonnegative DRC tolerances required')
    if scale is not None and (type(scale) not in (int, float) or not math.isfinite(scale) or scale <= 0):
        raise BridgeError('INVALID_TOOL_ARGUMENTS: positive scale denominator required')


def _frames(layers, extras, before, reference_crs, scale, unit, enforce_frames):
    ref = parse_crs(reference_crs) if reference_crs is not None else layers[0].crs
    expected_scale = scale if scale is not None else next((layer.scale for layer in layers if layer.scale), None)
    findings = []
    for layer in [*layers, *extras, *before]:
        try:
            check_frames(ref, layer.crs)
            check_frame_values(layer.crs, layer.reader.bbox if len(layer.geometries) else None, unit)
            if expected_scale is not None and layer.scale is not None and not math.isclose(expected_scale, layer.scale):
                raise BridgeError('AUDIT_CRS_MISMATCH: stored scale denominators differ')
        except BridgeError as exc:
            if enforce_frames:
                raise
            findings.append(_finding(str(exc).split(':')[0], 'geodesy', 'ERROR', str(exc),
                                     'Inspect the CRS, datum, stored scale and false eastings.', layer,
                                     coords=_coords(next(iter(layer.geometries), None))))
    return findings


def _baselines(layers, before, params, incremental, changed_record_ids, audit_layer):
    history, audits = {}, {}
    if incremental and before and len(layers) == len(before) and all(
            old.kind == new.kind for old, new in zip(before, layers)):
        changes = [_changes(old, new, changed_record_ids or {}) for old, new in zip(before, layers)]
        if all(4 * len(change.all_ids) <= max(len(old.ids), len(new.ids))
               for change, old, new in zip(changes, before, layers)):
            for old, new, change in zip(before, layers, changes):
                baseline = _cached(_DRC_LAYER_CACHE, _audit_key(old, params))
                if baseline is None:
                    baseline = audit_layer(old, params)
                audits[id(old)] = baseline
                history[id(new)] = old, baseline, change
    return history, audits


def _append_findings(findings, layer, audit, summary_only, violation_offset, violation_limit):
    for group in (audit.issues, audit.events, audit.arc_findings):
        if summary_only:
            findings.extend(group)
        elif violation_offset or violation_limit is not None:
            # Counts need every finding. Only materialize client-owned
            # dictionaries for records that can land on the requested page.
            start = max(0, violation_offset - len(findings))
            stop = len(group) if violation_limit is None else max(start, violation_offset + violation_limit - len(findings))
            findings.extend(group[:start])
            findings.extend(_public_findings(group[start:stop], layer))
            findings.extend(group[stop:])
        else:
            findings.extend(_public_findings(group, layer))


def _layer_report(layer, audit):
    reader, frame = layer.reader, layer.crs
    empty, valid = audit.empty, audit.valid
    return {'file': str(layer.path), 'sha256': layer.digest, 'type': layer.kind,
           'topology': {'features': len(reader.geom), 'invalid': int(np.count_nonzero(~valid)),
                        'empty': int(np.count_nonzero(empty))},
           'attributes': {'rows': len(reader.data), 'fields': len(reader.fields),
                          'aligned': len(reader.data) == len(layer.ids) == len(reader.geom),
                          'physical_ids_unique': len(set(layer.ids)) == len(layer.ids)},
           'crs': {'epsg': frame.to_epsg() if frame is not None else None,
                   'projected': frame.is_projected if frame is not None else None,
                   'false_easting': false_easting(frame), 'unit': frame_unit(frame),
                   'datum': frame.datum.name if frame is not None and frame.datum else None,
                   'scale': layer.scale}}


def _inspect(layers, extras, before, params, incremental, hints, audit_layer, findings, page):
    history, audits = _baselines(layers, before, params, incremental, hints, audit_layer)
    checked = []
    for layer in [*layers, *extras]:
        prior = history.get(id(layer))
        if prior and _audit_key(layer, params) == _audit_key(prior[0], params):
            audit = prior[1]
        elif incremental and history and not prior:
            # External label layers do not have a paired before_files entry.
            audit = _cached(_DRC_LAYER_CACHE, _audit_key(layer, params)) or audit_layer(layer, params)
        else:
            audit = audit_layer(layer, params, *(prior or ()))
        audits[id(layer)] = audit
        _append_findings(findings, layer, audit, *page)
        checked.append(_layer_report(layer, audit))
    return checked, audits, history


def _result(checked, findings, accounting, rules, lvs_status, summary_only, violation_offset, violation_limit):
    severities = [item['severity'] for item in findings]
    errors = severities.count('ERROR')
    warnings = severities.count('WARNING')
    summary = {'passed': errors == 0, 'error_count': errors, 'warning_count': warnings,
               'lvs_status': lvs_status,
               'severe_color_deviation_count': sum(bool(row.get('severe_color_deviation')) for row in findings),
               'accounting': accounting, 'rules_version': rules['version']}
    total = len(findings)
    if summary_only:
        summary.update(total_violations=total, returned_violations=0,
                       by_rule=dict(Counter(row['rule_id'] for row in findings)),
                       by_category=dict(Counter(row['category'] for row in findings)), summary_only=True)
        findings = []
    elif violation_offset or violation_limit is not None:
        stop = None if violation_limit is None else violation_offset + violation_limit
        findings = findings[violation_offset:stop]
        end = violation_offset + len(findings)
        summary.update(total_violations=total, returned_violations=len(findings),
                       violation_offset=violation_offset, next_violation_offset=end if end < total else None)
    return {'files': checked, 'checks': 'saved geometry validity, attribute alignment and coordinate compatibility',
            'violations': findings, 'summary': summary}


@audit_generation()
def run_drc_audit(files, reference_crs, *, label_files, before_files, legend_items, slib_path, exceptions,
                  rules_path, params, tolerances, unit, scale, root, enforce_frames, incremental,
                  changed_record_ids, page, read_layer, audit_layer):
    _validate(files, incremental, changed_record_ids, scale, (*params, *tolerances), *page)
    layers = [read_layer(file) for file in files]
    extras = [read_layer(file) for file in label_files or []]
    points = [*extras, *(layer for layer in layers if layer.role in ('label', 'labels', 'label_points', 'label_placement'))]
    if any(layer.kind != 'POINT' for layer in points):
        raise BridgeError('INVALID_TOOL_ARGUMENTS: label points must be WT layers')
    before = [read_layer(file) for file in before_files or []]
    rules = _stock_rules() if rules_path is None else json.loads(Path(rules_path).read_text(encoding='utf8'))
    findings = _frames(layers, extras, before, reference_crs, scale, unit, enforce_frames)
    same_frame = not findings
    checked, audits, history = _inspect(layers, extras, before, params, incremental, changed_record_ids,
                                        audit_layer, findings, page)
    polygons = [layer for layer in layers if layer.kind == 'POLYGON']
    if points:
        if len(points) != len(polygons):
            raise BridgeError('INVALID_TOOL_ARGUMENTS: bind one ordered label WT per WP')
        if same_frame:
            for point, polygon in zip(points, polygons):
                findings.extend(_label_findings(point, polygon, audits, history))

    lvs_status = 'SKIPPED_NO_LEGEND'
    if legend_items is not None or slib_path is not None:
        items, palette, project_exceptions, membership = _legend_sources(legend_items, slib_path, root)
        if not membership:
            findings.append(_finding('LVS_LEGEND_MEMBERSHIP_UNAVAILABLE', 'lvs', 'INFO',
                                     'Palette slots do not identify the entries of a project legend.',
                                     'Bind explicit legend items, a CLN or a legend_items.json manifest.', slib_path))
        findings.extend(_lvs(layers, items, palette, rules,
                             [*rules.get('exceptions', []), *project_exceptions, *(exceptions or [])],
                             membership, history))
        lvs_status = 'EXECUTED'
    accounting = None
    if before_files is not None and same_frame:
        accounting, drift = _account(before, layers, *tolerances, audits=audits)
        findings.extend(drift)
    return _result(checked, findings, accounting, rules, lvs_status, *page)
