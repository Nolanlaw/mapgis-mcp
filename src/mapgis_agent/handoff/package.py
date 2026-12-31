"""Orchestrate staged package creation and verify its complete membership."""

import math
import re
import xml.etree.ElementTree as ET
from pathlib import Path
from tempfile import TemporaryDirectory

import ezdxf
import pyogrio
from pyproj.exceptions import CRSError

from ..foundation import BridgeError
from ..io.crs_sidecar import sidecar_path
from .coreldraw import _read_cad, _write_cad
from .geosciml import _read_geosciml, _write_geosciml
from .gpkg import _read_gpkg, _write_gpkg
from .layers import _coordinate_contract, _fingerprint, _json, _load_json, _load_layer
from .styles import _layer_styles, _palette
from .surpac import DRILL_COLUMNS, _read_surpac, _write_surpac

TARGETS = ('arcgis_pro', 'surpac', 'coreldraw', 'qgis_gpkg', 'geosciml_lite')
DIMENSIONS = ('geometry', 'topology', 'curves', 'z_m', 'crs', 'attributes', 'symbols', 'layout', 'resources')
SCHEMA = 'mapgis-interchange/v1'
MANIFEST = 'interchange-manifest.json'
BOUNDS_TOLERANCE = 1e-7


def _retention(target, layers):
    has_regions = any(layer.kind == 'POLYGON' for layer in layers)
    has_curved_points = any(
        style.get('point_type') in (2, 3)
        for layer in layers
        if layer.kind == 'POINT'
        for style in layer.styles
    )
    geometry = (
        ('PARTIAL', 'WT 圆／弧以定位点表示。')
        if has_curved_points
        else ('LOSSLESS', '保留已解码 XY 坐标及要素计数。')
    )
    if target == 'surpac' and has_regions:
        geometry = ('PARTIAL', '面环输出为封闭线串，Surpac 不保留原面对象。')
    matrix = {
        'geometry': geometry,
        'topology': ('PARTIAL', '保留面环／弧段坐标，省略原生共享弧、结点 ID 与邻接关系。')
        if has_regions
        else ('DROPPED', '不携带 MapGIS 原生连通和物理拓扑索引。'),
        'curves': ('PARTIAL', '存储顶点保留，WT 圆弧不转换成目标曲线对象。')
        if has_curved_points
        else ('DROPPED', '仅交换已解码顶点，不重建 CAD 或 MapGIS 参数曲线。'),
        'z_m': ('PARTIAL', '钻孔高程和测深保留。二维矢量的 STR 高程使用显式填充值。')
        if target == 'surpac'
        else ('DROPPED', '本包以读取的平面矢量为准，不承诺原生 Z/M 字段或高程基准的保真。'),
        'crs': ('LOSSLESS', '保持 XY 数值，伴生契约记录原始 WKT2 与轴序。')
        if target != 'surpac'
        else ('PARTIAL', 'STR 列序为 Y 北、X 东、Z 高，坐标参考依赖伴生契约。'),
        'attributes': ('PARTIAL', '保留逻辑字段或联结标识，原生字段类型、字节和编码未完整映射。'),
        'symbols': ('PARTIAL', '保留原生样式参数和简化色值。Slib 子图、字库、花纹及线型需重新配置。'),
        'layout': ('DROPPED', '未交换 MPJ 页面、视口、图例排版和打印参数。'),
        'resources': ('DROPPED', '不复制 Slib、原厂字体、外链宿主资源。'),
    }
    return {key: {'status': status, 'reason': reason} for key, (status, reason) in matrix.items()}


def export_interchange_package(root, sources, target, output_dir, *, crs=None, metadata=None):
    """Publish a verified new folder under work/ or deliverables/.

    Bind saved native vectors with {file, expected_sha256, layer?}. Bare paths
    snapshot the current bytes. Surpac additionally needs metadata.drillholes
    (hash-bound collar/survey/lithology ledgers) and default_z for 2D vectors.
    Declared frames are labels for source coordinates. No reprojection is applied.
    """
    if target not in TARGETS:
        raise BridgeError('INTERCHANGE_TARGET')
    if not isinstance(sources, (list, tuple)) or not 1 <= len(sources) <= 100:
        raise BridgeError('INTERCHANGE_SOURCE: expected 1..100 saved vector layers')
    metadata = {} if metadata is None else metadata
    if not isinstance(metadata, dict) or not isinstance(metadata.get('colors', {}), dict):
        raise BridgeError('INTERCHANGE_METADATA')
    root = Path(root).resolve()
    output = (root / output_dir).resolve()
    if not any(
        output.is_relative_to(root / name) and output != root / name for name in ('work', 'deliverables')
    ):
        raise BridgeError('INTERCHANGE_WRITE_ROOT')
    if output.exists():
        raise BridgeError('OUTPUT_CONFLICT')

    snapshots = {}
    layers = [_load_layer(root, source, snapshots, cad=target == 'coreldraw') for source in sources]
    if len({layer.name.casefold() for layer in layers}) != len(layers):
        raise BridgeError('INTERCHANGE_LAYER: provide unique layer names')
    contract = _coordinate_contract(layers, crs, target)
    if target == 'surpac':
        contract['string_axis_order'] = ['Y=northing', 'X=easting', 'Z=elevation']
        contract['survey_dip'] = (
            'degrees from horizontal, negative down = inclination from vertical down minus 90'
        )
        contract['default_z_for_2d'] = metadata.get('default_z')
    palette = _palette()
    styles = _layer_styles(layers, metadata, palette['entries'])
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix='.interchange-', dir=output.parent) as staging:
        folder = Path(staging) / 'package'
        folder.mkdir()
        _json(folder / 'crs-contract.json', contract)
        extras = {}
        if target in ('arcgis_pro', 'qgis_gpkg'):
            _write_gpkg(folder, layers, contract, styles, qgis=target == 'qgis_gpkg', palette_rules=palette)
        elif target == 'surpac':
            extras['drillhole_counts'] = _write_surpac(folder, root, layers, contract, metadata, snapshots)
        elif target == 'coreldraw':
            _write_cad(folder, layers, contract, styles, palette)
        else:
            _write_geosciml(folder, layers, contract, metadata)
        _json(folder / 'layer-styles.json', styles)

        manifest = {
            'schema': SCHEMA,
            'target': target,
            'inputs': list(snapshots.values()),
            'outputs': [_fingerprint(path) for path in sorted(folder.iterdir())],
            'layers': [{'name': layer.name, 'source': layer.source, **layer.extent()} for layer in layers],
            'retention_matrix': _retention(target, layers),
            **extras,
        }
        _json(folder / MANIFEST, manifest)
        result = verify_interchange_package(folder)
        if any(
            sidecar_path(path).is_file() and sidecar_path(path) not in snapshots
            for path in snapshots
            if path.suffix.lower() in (".wt", ".wl", ".wp")
        ):
            raise BridgeError('STALE_SOURCE: a CRS companion appeared during export')
        if any(not path.is_file() or _fingerprint(path) != bound for path, bound in snapshots.items()):
            raise BridgeError('STALE_SOURCE: interchange input changed during export')
        if output.exists():
            raise BridgeError('OUTPUT_CONFLICT')
        folder.rename(output)
    return {**result, 'package_dir': str(output), 'manifest': str(output / MANIFEST)}


def _required_members(target, names):
    shared = {'crs-contract.json', 'layer-styles.json'}
    if target in ('arcgis_pro', 'qgis_gpkg'):
        shared.update({'layers.gpkg', 'field-dictionary.json'})
        if target == 'qgis_gpkg':
            shared.update(f'{name}.qml' for name in names)
    elif target == 'surpac':
        shared.update({'mapgis.str', *(f'{name}.csv' for name in DRILL_COLUMNS)})
    elif target == 'coreldraw':
        shared.update({'mapgis.dxf', 'preview.svg', 'dz-t-0179-2025-colors.json'})
    else:
        shared.update(f'{name}.geojson' for name in names)
    return shared


def _verify(folder):
    paths = {path.name: path for path in folder.iterdir()}
    if any(path.is_symlink() or path.is_junction() or not path.is_file() for path in paths.values()):
        raise BridgeError('INTERCHANGE_INTEGRITY: package members must be direct regular files')
    manifest = _load_json(paths[MANIFEST])
    target = manifest['target']
    if manifest['schema'] != SCHEMA or target not in TARGETS:
        raise BridgeError('INTERCHANGE_INTEGRITY: unknown schema or target')
    matrix = manifest['retention_matrix']
    if set(matrix) != set(DIMENSIONS) or any(
        item['status'] not in ('LOSSLESS', 'PARTIAL', 'DROPPED') or not item['reason']
        for item in matrix.values()
    ):
        raise BridgeError('INTERCHANGE_INTEGRITY: invalid retention declaration')
    layers = manifest['layers']
    names = [layer['name'] for layer in layers]
    if (
        not names
        or len(set(names)) != len(names)
        or not all(re.fullmatch(r'[^\W\d]\w{0,62}', name) for name in names)
    ):
        raise BridgeError('INTERCHANGE_INTEGRITY: unsafe or duplicate layer name')
    outputs = {row['name']: row for row in manifest['outputs']}
    members = _required_members(target, names)
    if (
        set(outputs) != members
        or paths.keys() != (members | {MANIFEST})
        or len(outputs) != len(manifest['outputs'])
    ):
        raise BridgeError('INTERCHANGE_INTEGRITY: unexpected, unlisted or missing package member')
    if any(_fingerprint(paths[name]) != row for name, row in outputs.items()):
        raise BridgeError('INTERCHANGE_INTEGRITY: output SHA-256 or byte size differs')
    for source in manifest['inputs']:
        if (
            not re.fullmatch('[0-9a-f]{64}', source['sha256'])
            or type(source['bytes']) is not int
            or source['bytes'] < 1
        ):
            raise BridgeError('INTERCHANGE_INTEGRITY: invalid source provenance')
    if any(layer['source'] not in manifest['inputs'] for layer in layers):
        raise BridgeError('INTERCHANGE_INTEGRITY: layer lacks source provenance')

    contract = _load_json(paths['crs-contract.json'])
    styles = _load_json(paths['layer-styles.json'])
    if contract['axis_order'] != 'xy' or styles.keys() != set(names):
        raise BridgeError('INTERCHANGE_READBACK: inconsistent CRS or style contract')
    if target in ('arcgis_pro', 'qgis_gpkg'):
        actual = _read_gpkg(
            folder,
            names,
            contract,
            qgis=target == 'qgis_gpkg',
            expected_counts={layer['name']: layer['feature_count'] for layer in layers},
        )
    elif target == 'surpac':
        if contract['string_axis_order'] != ['Y=northing', 'X=easting', 'Z=elevation']:
            raise BridgeError('INTERCHANGE_READBACK: invalid STR axis contract')
        actual = _read_surpac(folder, manifest)
    elif target == 'coreldraw':
        palette = _load_json(paths['dz-t-0179-2025-colors.json'])
        if palette['standard'] != 'DZ/T 0179-2025' or not palette['entries']:
            raise BridgeError('INTERCHANGE_READBACK: missing RGB/CMYK reference')
        actual = _read_cad(folder, styles)
    else:
        actual = _read_geosciml(folder, layers, contract)

    for layer in layers:
        observed = actual[layer['name']]
        if observed['feature_count'] != layer['feature_count'] or not all(
            math.isclose(a, b, rel_tol=0.0, abs_tol=BOUNDS_TOLERANCE)
            for a, b in zip(observed['bounds'], layer['bounds'], strict=True)
        ):
            raise BridgeError('INTERCHANGE_READBACK: feature count or XY bounds differ')
    return {
        'verified': True,
        'target': target,
        'feature_count': sum(row['feature_count'] for row in actual.values()),
        'layers': actual,
        'verified_outputs': sorted(outputs),
        'retention_matrix': matrix,
    }


def verify_interchange_package(package_dir):
    """Check output bytes and structurally read every member, independently of input files."""
    try:
        return _verify(Path(package_dir))
    except BridgeError:
        raise
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
        CRSError,
        ezdxf.DXFError,
        pyogrio.errors.DataSourceError,
        ET.ParseError,
    ) as exc:
        raise BridgeError('INTERCHANGE_READBACK: malformed or unreadable package') from exc
