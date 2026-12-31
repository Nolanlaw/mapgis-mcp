"""Bind modern CRS metadata to unchanged MapGIS 6.x drawing coordinates."""
from __future__ import annotations

import json
import math
import os
from pathlib import Path
import stat
import struct
import warnings

from pyproj import CRS
from pyproj.exceptions import CRSError

from ..foundation import BridgeError, atomic_write_json, json_text, sha


SCHEMA_VERSION = 'mapgis-crs-sidecar/v1'
NATIVE_HEADER = {
    'mode': 'user_drawing_unscaled', 'coordinate_type': 0, 'unit_code': 0,
    'projection_code': 0, 'ellipsoid_code': 0, 'stored_map_scale': 0.0,
    'geodetic_reference': 'declared_wkt2_only',
}


def sidecar_path(file_path):
    path = Path(file_path)
    return path.with_name(path.name + '.crs.json')


def explicit_crs(value: dict) -> CRS | None:
    # A named native grid is useful even when the old file has no datum metadata.
    if value.get("kind") == "local":
        reference = value.get("reference_sha256", "")
        if (value.get("axis_order") != "xy" or not value.get("name")
                or value.get("unit") not in {"metre", "millimetre", "unknown"}
                or len(reference) != 64 or any(c not in "0123456789abcdef" for c in reference)):
            raise BridgeError("EXPLICIT_LOCAL_FRAME: name, xy axes, unit and reference_sha256 required")
        return None
    definition = value.get("definition", "")
    if value.get("axis_order") != "xy" or not isinstance(definition, str) or not (
        definition.upper().startswith(("EPSG:", "PROJCRS[", "GEOGCRS[", "PROJCS[", "GEOGCS["))
        or "+proj=" in definition and ("+datum=" in definition or "+ellps=" in definition)
    ):
        raise BridgeError("EXPLICIT_CRS: supply EPSG/WKT or full PROJ definition with datum/ellipsoid and axis_order=xy; no guessed UTM datum")
    declared = CRS.from_user_input(definition)
    if "declared_proj4" in value:
        _validate_proj4(declared, value["declared_proj4"])
    return declared


def _sidecar_snapshot(path: Path) -> tuple[tuple[int | None, int | None, str | None], bytes | None]:
    # Apply the contract's file restrictions before reading even on a cache hit.
    try:
        info = path.lstat()
    except FileNotFoundError:
        return (None, None, None), None
    except OSError as exc:
        raise BridgeError(f"CRS_SIDECAR_INVALID: {path.name}") from exc
    if not stat.S_ISREG(info.st_mode) or info.st_size > 1024 * 1024:
        raise BridgeError(f"CRS_SIDECAR_INVALID: {path.name}")
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise BridgeError(f"CRS_SIDECAR_INVALID: {path.name}") from exc
    if len(raw) != info.st_size:
        raise BridgeError("STALE_DURING_READ: CRS sidecar changed while it was inspected")
    return (info.st_mtime_ns, info.st_size, sha(raw)), raw


def _as_crs(value):
    if isinstance(value, dict):
        if value.get('kind') == 'local':
            return None
        value = value.get('definition', value.get('declared_wkt2', value.get('declared_epsg')))
    return CRS.from_user_input(value) if value else None


def validate_declared_crs_compatibility(actual_crs, declared_crs, bounds=None, *, allow_unknown=False):
    """Validate one coordinate frame. A real transform checks its two frames separately."""
    try:
        actual, declared = _as_crs(actual_crs), _as_crs(declared_crs)
    except (CRSError, ValueError, TypeError) as exc:
        raise BridgeError("CRS_MISMATCH: invalid coordinate reference") from exc
    if actual is None and not allow_unknown:
        raise BridgeError("CRS_MISMATCH: unknown source coordinate reference")
    if actual is not None and (declared is None or not actual.equals(declared, ignore_axis_order=True)):
        raise BridgeError(f"CRS_MISMATCH: {actual.name} cannot be relabelled as "
                          f"{declared.name if declared else 'local'} without transformation")
    if declared is not None and isinstance(declared_crs, dict) and 'declared_proj4' in declared_crs:
        _validate_proj4(declared, declared_crs['declared_proj4'])
    if bounds is not None and declared is not None:
        try:
            x0, y0, x1, y1 = map(float, bounds)
        except (TypeError, ValueError) as exc:
            raise BridgeError("CRS_MISMATCH: invalid bounds") from exc
        if not all(map(math.isfinite, (x0, y0, x1, y1))) or x0 > x1 or y0 > y1:
            raise BridgeError("CRS_MISMATCH: invalid bounds")
        degrees = -180 <= x0 <= x1 <= 180 and -90 <= y0 <= y1 <= 90
        if declared.is_geographic and not degrees:
            raise BridgeError("CRS_MISMATCH: geographic coordinates outside longitude/latitude bounds")
        # Small coordinates alone do not prove a unit mismatch. For CGCS2000
        # Gauss-Krüger zones the ellipsoid's geographic area and the zone's
        # false easting disambiguate a raw Chinese lon/lat pair.
        if degrees and declared.is_projected and 4491 <= (declared.to_epsg() or 0) <= 4554:
            area = CRS.from_epsg(4490).area_of_use
            if area.west <= x0 <= x1 <= area.east and area.south <= y0 <= y1 <= area.north:
                raise BridgeError("CRS_MISMATCH: longitude/latitude values in a CGCS2000 metre zone")
    return declared


def _validate_proj4(crs, supplied):
    # PROJ strings lose datum details (notably CGCS2000). Compare against the
    # canonical projection exported from this WKT, not the richer WKT directly.
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        canonical = crs.to_proj4()
    if supplied == canonical:
        return
    try:
        if not isinstance(supplied, str) or not CRS.from_user_input(canonical).equals(
                CRS.from_user_input(supplied), ignore_axis_order=True):
            raise ValueError("different projections")
    except (CRSError, TypeError, ValueError) as exc:
        raise BridgeError("CRS_MISMATCH: declared_proj4 conflicts with declared_wkt2") from exc


def _parameter(crs, code, angular=False):
    operation = crs.coordinate_operation
    if operation is None:
        return None
    for parameter in operation.params:
        if parameter.code == code:
            if angular and math.isclose(parameter.unit_conversion_factor, math.pi / 180, rel_tol=1e-12):
                return float(parameter.value)
            value = parameter.value * parameter.unit_conversion_factor
            return math.degrees(value) if angular else float(value)
    return None


def _zone(epsg, false_easting):
    if epsg is not None:
        for start, end, first, width in ((4491, 4501, 13, 6), (4502, 4512, 13, 6),
                                         (4513, 4533, 25, 3), (4534, 4554, 25, 3)):
            if start <= epsg <= end:
                return first + epsg - start, width
    if false_easting is not None:
        prefixed = (false_easting - 500_000) / 1_000_000
        if 1 <= prefixed <= 60 and prefixed.is_integer():
            return int(prefixed), None
    return None, None


def _details(crs):
    epsg = crs.to_epsg(min_confidence=100)
    offset = _parameter(crs, '8806')
    zone, width = _zone(epsg, offset)
    el = crs.ellipsoid
    return {'declared_epsg': epsg, 'false_easting_m': offset, 'zone': zone,
            'zone_width_degrees': width, 'central_meridian': _parameter(crs, '8802', angular=True),
            'ellipsoid': {'name': el.name, 'semi_major_m': el.semi_major_metre,
                          'semi_minor_m': el.semi_minor_metre, 'inverse_flattening': el.inverse_flattening}}


def _check_native_header(blob):
    if (len(blob) < 260 or blob[91:93] != b'\0\0' or blob[109:111] != b'\0\0'
            or struct.unpack_from('<d', blob, 143)[0] != 0.0):
        raise BridgeError('CRS_SIDECAR_NATIVE_HEADER: expected an unscaled user drawing')


def make_crs_sidecar(file_name, blob, crs):
    _check_native_header(blob)
    if not (crs.is_geographic or crs.is_projected) or len(crs.axis_info) != 2:
        raise BridgeError('CRS_SIDECAR_2D_EARTH_CRS_REQUIRED')
    with warnings.catch_warnings():
        warnings.filterwarnings('ignore', message='You will likely lose important projection information')
        proj4 = crs.to_proj4()
    return {'schema_version': SCHEMA_VERSION, 'file_name': file_name, 'file_sha256': sha(blob),
            'declared_wkt2': crs.to_wkt(version='WKT2_2019'), 'declared_proj4': proj4, 'axis_order': 'xy',
            'ground_coordinates_preserved': True, 'native_header_representation': dict(NATIVE_HEADER),
            **_details(crs)}


def read_crs_sidecar(file_path, *, file_bytes=None):
    """Return the validated document and WKT CRS, or None for a legacy file."""
    path = Path(file_path)
    sidecar = sidecar_path(path)
    if not os.path.lexists(sidecar):
        return None
    try:
        if not sidecar.is_file() or sidecar.is_symlink() or sidecar.stat().st_size > 1024 * 1024:
            raise ValueError('expected a regular JSON sidecar')
        contract = json.loads(sidecar.read_text(encoding='utf-8'))
    except (OSError, ValueError) as exc:
        raise BridgeError(f'CRS_SIDECAR_INVALID: {sidecar.name}') from exc
    data = path.read_bytes() if file_bytes is None else file_bytes
    return _validate_contract(path, contract, data)


def _validate_contract(path, contract, data):
    sidecar = sidecar_path(path)
    if not isinstance(contract, dict) or contract.get('schema_version') != SCHEMA_VERSION:
        raise BridgeError(f'CRS_SIDECAR_INVALID: {sidecar.name}')
    if contract.get('file_name') != path.name or contract.get('file_sha256') != sha(data):
        raise BridgeError(f'CRS_SIDECAR_STALE: {sidecar.name}')
    _check_native_header(data)
    try:
        crs = CRS.from_wkt(contract['declared_wkt2'])
        if (not (crs.is_geographic or crs.is_projected) or len(crs.axis_info) != 2 or
                contract.get('axis_order') != 'xy' or contract.get('ground_coordinates_preserved') is not True or
                contract.get('native_header_representation') != NATIVE_HEADER or
                not isinstance(contract.get('declared_proj4'), str)):
            raise ValueError('invalid declared 2D contract')
        for key, actual in _details(crs).items():
            if key == 'ellipsoid':
                supplied = contract[key]
                if any(not math.isclose(supplied[k], actual[k], rel_tol=1e-12, abs_tol=1e-12)
                       for k in ('semi_major_m', 'semi_minor_m', 'inverse_flattening')):
                    raise ValueError(key)
            elif contract[key] != actual:
                raise ValueError(key)
    except (CRSError, KeyError, TypeError, ValueError) as exc:
        raise BridgeError(f'CRS_SIDECAR_INVALID: {sidecar.name}') from exc
    _validate_proj4(crs, contract['declared_proj4'])
    return contract, crs


def resolve_effective_crs(file_path, reader, *, file_bytes=None):
    contract = read_crs_sidecar(file_path, file_bytes=file_bytes)
    actual = getattr(reader, 'crs', None) or None
    if contract is None:
        return actual
    return validate_declared_crs_compatibility(actual, contract[1], getattr(reader, 'bbox', None),
                                               allow_unknown=True)


def rebuild_crs_sidecar_for_output(source_contract, output_path, candidate_sha256):
    """Keep the exact WKT, metadata and extension fields, rebinding only identity."""
    return {**source_contract, 'file_name': Path(output_path).name, 'file_sha256': candidate_sha256}


def write_crs_sidecar(file_path, contract, *, file_bytes=None):
    data = Path(file_path).read_bytes() if file_bytes is None else file_bytes
    if isinstance(contract, CRS):
        contract = make_crs_sidecar(Path(file_path).name, data, contract)
    _validate_contract(Path(file_path), contract, data)
    if len(json_text(contract).encode('utf-8')) > 1024 * 1024:
        raise BridgeError("CRS_SIDECAR_INVALID: sidecar too large")
    atomic_write_json(sidecar_path(file_path), contract)
    if read_crs_sidecar(file_path, file_bytes=data)[0] != contract:
        raise BridgeError("CRS_SIDECAR_STALE: failed readback")
    return sidecar_path(file_path)


def bind_sidecar(receipt, raw):
    """Bind sidecar absence too, so a late addition cannot silently change the frame."""
    receipt['source_sidecar_sha256'] = sha(raw) if raw is not None else None
    if raw is not None:
        contract = json.loads(raw)
        if contract['file_sha256'] != receipt['source_sha256']:
            raise BridgeError("CRS_SIDECAR_STALE")
        receipt['source_sidecar'] = contract
        output = rebuild_crs_sidecar_for_output(contract, receipt['output'], receipt['candidate_sha256'])
        receipt['crs_sidecar'] = str(sidecar_path(receipt['output']))
        receipt['sidecar_sha256'] = sha(json_text(output).encode("utf-8"))


def check_source_sidecar(receipt):
    if 'source_sidecar_sha256' in receipt:
        try:
            (_, _, current), _ = _sidecar_snapshot(sidecar_path(receipt['source']))
        except BridgeError as exc:
            raise BridgeError("CRS_SIDECAR_STALE: source companion changed") from exc
        if current != receipt['source_sidecar_sha256']:
            raise BridgeError("CRS_SIDECAR_STALE: source companion changed")


def output_sidecar_bytes(receipt):
    if 'source_sidecar' not in receipt:
        return None
    contract = rebuild_crs_sidecar_for_output(receipt['source_sidecar'], receipt['output'],
                                               receipt['candidate_sha256'])
    return json_text(contract).encode('utf-8')
