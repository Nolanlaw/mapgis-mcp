"""Compare coverage and area across ordered saved layers."""
import numpy as np
import pandas as pd
import shapely

from .layers import _finding


def _filled_count(column):
    if column.dtype.kind in 'iubMm':
        return len(column)
    # scalar() nulls non-finite floats, but pd.NA and NaT retain nonblank tokens.
    if column.dtype.kind == 'f':
        return int(np.isfinite(column).fillna(True).sum())
    missing = column.isna()
    if missing.any():
        missing &= ~column.astype(object).isin((pd.NA, pd.NaT))
    blank = column.astype(str).str.strip().eq('')
    return int((~missing & ~blank & ~column.isin((np.inf, -np.inf))).sum())


def _layer_ledger(layer, areas=None):
    if layer.kind == 'POLYGON' and areas is None:
        areas = shapely.area(layer.array)
    data = layer.reader.data
    return (float(areas.sum()) if areas is not None else 0, len(layer.ids),
            sum(_filled_count(column) for _, column in data.items()), data.size)


def _ledger(layers, audits=None):
    area = records = filled = cells = 0
    for layer in layers:
        audit = audits.get(id(layer)) if audits else None
        a, n, f, c = audit.ledger if audit else _layer_ledger(layer)
        area += a
        records += n
        filled += f
        cells += c
    return {'total_area': area, 'record_count': records, 'nonempty_attributes': filled,
            'attribute_cells': cells, 'attribute_coverage': filled / cells if cells else 1.0}


def _account(before, after, area_tol, record_tol, coverage_tol, audits=None):
    baseline, current = _ledger(before, audits), _ledger(after, audits)
    area = current['total_area'] - baseline['total_area']
    rate = area / baseline['total_area'] if baseline['total_area'] else (None if area else 0.0)
    records = current['record_count'] - baseline['record_count']
    coverage = current['attribute_coverage'] - baseline['attribute_coverage']
    result = {'before': baseline, 'after': current, 'area_delta': area, 'area_change_rate': rate,
              'record_delta': records, 'attribute_coverage_delta': coverage}
    findings = []
    if rate is None or abs(rate) > area_tol:
        findings.append(_finding('ACCOUNTING_AREA_DRIFT', 'accounting', 'ERROR', 'Mapped area changed beyond tolerance.',
                                 'Reconcile area, shared boundaries and intentional edits.'))
    if abs(records) > record_tol or coverage < -coverage_tol:
        findings.append(_finding('ACCOUNTING_RECORD_LOSS', 'accounting', 'WARNING',
                                 'Feature-count change or coverage loss exceeds tolerance.',
                                 'Reconcile physical records and missing attribute values.'))
    return result, findings
