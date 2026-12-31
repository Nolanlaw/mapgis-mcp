"""Column-wise assay validation and per-face descriptive anomaly indices."""
from dataclasses import dataclass
import math

import numpy as np

from ..foundation import BridgeError, scalar


@dataclass
class SampleValues:
    ids: list
    points: list
    labels: list
    columns: list
    measurements: np.ndarray

    @classmethod
    def read(cls, data, ids, points, elements, p):
        columns = [e.value_field for e in elements]
        if any(field not in data.columns for field in columns):
            raise BridgeError('COMBINATION_FIELD: measurement field missing')
        if any(str(field).startswith('__CM') for field in data.columns):
            raise BridgeError('COMBINATION_FIELD: __CM prefix belongs to derived flags')
        arrays = [data[field].to_numpy(copy=False) for field in columns]
        if any(a.dtype.kind not in 'iuf' or not np.isfinite(a).all() or (a < 0).any() for a in arrays):
            raise BridgeError('COMBINATION_MEASUREMENTS: finite nonnegative exact values required; resolve censored/missing/sentinel results explicitly, never substitute zero')
        labels = data[p.sample_id_field].tolist() if p.sample_id_field else [None] * len(ids)
        return cls(ids, points, labels, columns, np.column_stack(arrays))

    def flags(self, elements, comparison):
        thresholds = np.array([e.threshold for e in elements])
        compare = np.greater_equal if comparison == 'ge' else np.greater
        flags = compare(self.measurements, thresholds).astype(np.uint8)
        names = [f'__CM{i:02d}' for i in range(1, len(elements) + 1)]
        return {str(rid): dict(zip(names, row)) for rid, row in zip(self.ids, flags.tolist())}

    def input_rows(self):
        return [[rid, scalar(label), point.x, point.y, *row]
                for rid, label, point, row in zip(self.ids, self.labels, self.points, self.measurements.tolist())]


def _finite(value):
    if not math.isfinite(value):raise BridgeError('COMBINATION_NUMERIC_RANGE')
    return float(value)


def _strength(values,elements,members,rule):
    if not values:return None
    weights=[elements[i].weight for i in members]
    try:
        if rule=='weighted_mean_member_ratio':
            peak=max(weights);weights=[w/peak for w in weights];total=math.fsum(weights)
            result=math.fsum(v*(w/total) for v,w in zip(values,weights))
        elif rule=='weighted_sum_member_ratio':result=math.fsum(v*w for v,w in zip(values,weights))
        else:result=max(v*w for v,w in zip(values,weights))
    except (ValueError,OverflowError) as exc:raise BridgeError('COMBINATION_NUMERIC_RANGE') from exc
    return _finite(result)


def _element_indices(data, n, element):
    mean = float(data['MEAN']) if n else None
    return {
        'unit': element.unit, 'threshold': element.threshold, 'background': element.background,
        'weight': element.weight, 'mean': mean, 'minimum': float(data['MIN']) if n else None,
        'maximum': float(data['MAX']) if n else None, 'sample_sd': float(data['SD']) if n > 1 else None,
        'above_threshold': int(data['ABOVE']),
    }


def _summary_columns(data, elements, areas):
    counts = data['N_SAMPLES'].to_numpy()
    columns = []
    for i, element in enumerate(elements, 1):
        prefix = f'E{i:02d}_'
        series = {key: data[prefix + key].to_numpy() for key in ('MEAN', 'MIN', 'MAX', 'SD', 'ABOVE')}
        means = np.where(counts > 0, series['MEAN'], 0.)
        with np.errstate(over='ignore', invalid='ignore'):
            series['RATIO'] = means / element.threshold
            series['SCALE'] = series['RATIO'] * areas
            if element.background is not None:
                series['RNAP'] = ((means - element.background) / element.background) * areas
        columns.append(series)
    return counts, columns


def _centres(samples, indices, row, element, i, centres, limit):
    detail = row['elements'][element.name]
    highest = detail['maximum']
    ids = row['sample_record_ids']
    maxima = [rid for rid in ids if samples.measurements[indices[rid], i] == highest]
    if len(centres) + len(maxima) > limit:
        raise BridgeError('COMBINATION_LIMIT: concentration centre rows exceed max_pairs')
    detail['maximum_sample_record_ids'] = maxima
    for rid in maxima:
        point = samples.points[indices[rid]]
        centres.append([row['id'], element.name, rid, highest, point.x, point.y])


def face_indices(data, faces, relations, matches, elements, p, factor, samples):
    features, centres, out_updates = [], [], {}
    indices = {rid: i for i, rid in enumerate(samples.ids)}
    areas = np.array([_finite(g.area * factor**2) for g, _ in faces])
    counts, columns = _summary_columns(data, elements, areas / 1e6)
    for index, ((_, members), relation) in enumerate(zip(faces, relations)):
        number = index + 1
        n, area = int(counts[index]), float(areas[index])
        km2 = area / 1e6
        row={'id':number,'members':[elements[i].name for i in members],'source_records':relation,'area_m2':area,'area_km2':km2,
            'sample_count':n,'sample_record_ids':matches[index]['right_record_ids'],'elements':{},'strength':None,
            'status':'NO_SAMPLES' if n==0 else 'ONE_SAMPLE' if n==1 else 'REPORTED'}
        native={}
        for i, (element, series) in enumerate(zip(elements, columns)):
            prefix = f'E{i+1:02d}_'
            detail = _element_indices({k: v[index] for k, v in series.items()}, n, element)
            for key, name in (('RATIO', 'ratio_to_threshold'), ('SCALE', 'scale_threshold_km2'), ('RNAP', 'rnap_km2')):
                value = _finite(series[key][index]) if n and key in series else None
                detail[name] = native[prefix + key] = value
            row['elements'][element.name] = detail
            if p.concentration_centres and i in members:
                _centres(samples, indices, row, element, i, centres, p.max_pairs)
        ratios=[row['elements'][elements[i].name]['ratio_to_threshold'] for i in members] if n else []
        row['strength']=_strength(ratios,elements,members,p.strength_rule);native['STRENGTH']=row['strength']
        if any(v is not None and v==p.undefined_numeric_value for v in native.values()):raise BridgeError('COMBINATION_UNDEFINED_COLLISION: choose another negative undefined_numeric_value')
        out_updates[str(number)]={k:p.undefined_numeric_value if v is None else v for k,v in native.items()};features.append(row)
    return features, centres, out_updates
