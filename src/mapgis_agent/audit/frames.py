"""Geodetic compatibility and coordinate plausibility."""
import math

from pyproj import CRS
from pyproj.exceptions import CRSError

from ..foundation import BridgeError
from ..io.crs_sidecar import _parameter


def parse_crs(value):
    if value is None or (isinstance(value, str) and value.upper() == 'LOCAL'):
        return None
    try:
        return CRS.from_user_input(value)
    except (CRSError, ValueError, TypeError) as exc:
        raise BridgeError('AUDIT_CRS_MISMATCH: invalid coordinate reference system') from exc


def false_easting(crs):
    if not crs or crs.coordinate_operation is None:
        return None
    return next((float(p.value) for p in crs.coordinate_operation.params if p.code == '8806'), None)


def _central_meridian(crs):
    return _parameter(crs, '8802', angular=True) if crs else None


def _prefixed_zone_number(offset):
    if offset is None or not math.isfinite(offset):
        return None
    zone = round((offset - 500_000) / 1_000_000)
    if (13 <= zone <= 23 or 25 <= zone <= 45) and math.isclose(
            offset, zone * 1_000_000 + 500_000, rel_tol=0, abs_tol=1e-3):
        return zone
    return None


def check_frames(left, right):
    left, right = left or None, right or None
    if left is None and right is None:
        return
    if left is None or right is None or left.is_projected != right.is_projected:
        raise BridgeError('AUDIT_UNPROJECTED_MIX')
    if left.equals(right, ignore_axis_order=True):
        return
    if left.is_projected and right.is_projected:
        a, b = false_easting(left), false_easting(right)
        if a is not None and b is not None:
            lon_a, lon_b = _central_meridian(left), _central_meridian(right)
            if lon_a is not None and lon_b is not None:
                if not math.isclose(lon_a, lon_b, rel_tol=0, abs_tol=1e-9):
                    raise BridgeError('AUDIT_CRS_MISMATCH')
                delta = abs(a - b)
                millions = round(delta / 1_000_000)
                if millions and math.isclose(delta, millions * 1_000_000, rel_tol=0, abs_tol=1e-3):
                    raise BridgeError('AUDIT_FALSE_EASTING')
            if (math.isclose(min(a, b), 500_000, rel_tol=0, abs_tol=1e-3)
                    and _prefixed_zone_number(max(a, b)) is not None):
                raise BridgeError('AUDIT_FALSE_EASTING')
    raise BridgeError('AUDIT_CRS_MISMATCH')


def normalize_unit(unit):
    value = unit.strip().lower()
    return {'meter': 'm', 'meters': 'm', 'metre': 'm', 'metres': 'm', 'degrees': 'degree',
            'deg': 'degree', 'feet': 'ft', 'foot': 'ft', 'millimeter': 'mm',
            'millimetre': 'mm', 'us survey foot': 'us-ft'}.get(value, value)


def frame_unit(crs):
    return normalize_unit(crs.axis_info[0].unit_name) if crs and crs.axis_info else None


def check_frame_values(crs, bounds=None, unit=None):
    if unit is not None and crs and normalize_unit(unit) != frame_unit(crs):
        raise BridgeError('AUDIT_CRS_MISMATCH: declared unit differs from CRS axes')
    if bounds is None or not crs:
        return
    offset = false_easting(crs)
    eastings = (float(bounds[0]), float(bounds[2]))
    # Native headers can decode to a custom CRS without an authority identifier
    # while still exposing the exact projection offset.
    if _prefixed_zone_number(offset) is not None and any(abs(x - offset) > 500_000 for x in eastings):
        raise BridgeError('AUDIT_FALSE_EASTING')
    if (offset is not None and math.isclose(offset, 500_000, rel_tol=0, abs_tol=1e-3)
            and any(13_000_000 <= x < 24_000_000 or 25_000_000 <= x < 46_000_000 for x in eastings)):
        raise BridgeError('AUDIT_FALSE_EASTING')

    northings = (float(bounds[1]), float(bounds[3]))
    if crs.is_geographic and frame_unit(crs) == 'degree' and any(abs(y) > 90 for y in northings):
        raise BridgeError('AUDIT_LATITUDE_RANGE: latitude outside [-90, 90] degrees')
    if (offset is not None and math.isclose(offset, 500_000, rel_tol=0, abs_tol=1e-3)
            and any(abs(x) > 1_000_000 for x in eastings)
            and all(0 <= y <= 1_000_000 for y in northings)):
        epsg = crs.to_epsg()
        if epsg is None or 4502 <= epsg <= 4512 or 4534 <= epsg <= 4554:
            raise BridgeError('AUDIT_XY_SWAPPED: probable northing/easting reversal in unprefixed grid')
