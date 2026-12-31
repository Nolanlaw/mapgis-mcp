"""Versioned operation discovery. A native menu entry is not an executable API."""
from __future__ import annotations

from copy import deepcopy
from functools import cache, lru_cache
import json
from hashlib import sha256
from math import log1p
from pathlib import Path
import re
from unicodedata import normalize

from .registry.schemas import input_schema


# Freeze descriptions with the Python revision that registered the tools.
# The legacy base remains byte-identical for already-running older servers;
# Only a runtime importing this revision discovers the additive family catalogs.
_CATALOG = [item for name in ('operations.json','volume-operations.json','raster-operations.json','exchange-operations.json','geochemistry-operations.json','database-operations.json','multimedia-operations.json','sdk-operations.json','private-control-operations.json')
            for item in json.loads(Path(__file__).with_name(name).read_text(encoding='utf8'))]
_SPRINT2 = {
    'drc.audit': ('mapgis_audit_check', 'cartography', '地质制图质检 / DRC LVS',
                  'Check topology, map/legend agreement, CRS and spatial accounting.'),
    'labels.place': ('mapgis_place_labels', 'cartography', 'WT 注记避让 / annotation placement',
                     'Propose editable native point.move updates and measure overlap.'),
    'preview.render': ('mapgis_render_preview', 'cartography', 'PNG 视觉预览 / visual preview',
                       'Render ordered saved layers, DRC crops, or a pixel comparison.'),
    'fdr.export': ('mapgis_export_fdr', 'artifact', 'FDR 黑匣子 / redacted evidence',
                   'Package checkpoint or recomputation evidence with structured redaction.'),
    'abi.probe': ('mapgis_probe_abi', 'native', 'ABI 安装探测 / native runtime profile',
                  'Compare installed x86 module digests with known compatibility profiles.'),
}
_CATALOG.extend({'id': identity, 'name': title, 'module': module, 'parameters': {},
                 'validation': scope, 'validation_scope': scope, 'op_version': '1.0',
                 'execution': {'kind': 'mcp', 'tool': tool, 'backend': 'sprint2'}}
                for identity, (tool, module, title, scope) in _SPRINT2.items())
_SPRINT3 = {
    'crs.modern_create': ('mapgis_prepare_modern_crs', 'projection', 'CGCS2000 原生图层及 CRS 伴生契约',
                          'Stage native WT/WL/WP and a SHA-256-bound WKT2 declaration as one artifact.', 'sidecar'),
    'section.drillhole_workflow': ('mapgis_prepare_drillhole_workflow', 'geology', '钻孔剖面与多道柱状图',
                                  'Prepare independent editable native MPJs from hash-bound drilling ledgers.', 'mapgis_native'),
    'ui.macro_run': ('mapgis_run_ui_macro', 'native', '私有桌面状态验证宏',
                     'Verify each action against a fresh observation and optionally reopen owned outputs.', 'mapgis_owned_private_ui'),
    'geology.section_workflow': ('mapgis_prepare_drillhole_workflow', 'geology', '钻孔剖面工作流与多道柱状图',
                                 'Build editable section and column MPJs with a hash-bound drillhole exchange ledger.', 'mapgis_native'),
    'ui.verified_macro': ('mapgis_run_ui_macro', 'native', '验证式 UI 宏及磁盘回读',
                          'Verify private UI preconditions, postconditions, hashes and native readback.', 'mapgis_owned_private_ui'),
    'dbs.multisheet_validate': ('mapgis_dbs_multisheet_validate', 'cartography', '多图幅字段字典及 CRS 校验',
                                'Check ordered native attribute dictionaries, false easting and standard sheet adjacency.', 'dbs'),
    'dbs.multisheet_edge_match': ('mapgis_dbs_multisheet_edge_match', 'cartography', '图幅接边报告及中点缝合',
                                  'Measure WL/WP seam gaps and attribute conflicts. Optionally write a midpoint branch.', 'dbs'),
    'dbs.multisheet_build': ('mapgis_dbs_multisheet_build', 'cartography', '多图幅图库索引账本',
                             'Persist standard sheet IDs, bounds, CRS contracts, input hashes and seam evidence.', 'dbs'),
    'dbs.multisheet_window': ('mapgis_dbs_multisheet_window', 'cartography', '多图幅窗口裁剪合并',
                              'Clip a window in a DBS ledger frame and export editable WT/WL/WP with source row lineage.', 'dbs'),
    'native.l2_probe': ('mapgis_probe_native_l2', 'native', 'L2 命名 DLL 投影参数只读探针',
                        'Decode a bounded MapGIS 4.x or 5.x projection block in an isolated exact-build x86 worker.', 'mapgis_native'),
    'native.survey_wt_normalize': ('mapgis_normalize_survey_wt', 'native', '数字测量 WT 文件头规范化',
                                   'Repair evidenced WT header offsets and scale on a fresh copy and reopen with BAS60.', 'mapgis_native'),
}
_CATALOG.extend({'id': identity, 'name': title, 'module': module, 'parameters': {},
                 'validation': scope, 'validation_scope': scope, 'op_version': '1.0',
                 'execution': {'kind': 'mcp', 'tool': tool, 'backend': backend}}
                for identity, (tool, module, title, scope, backend) in _SPRINT3.items())
_SPRINT4 = {
    'interchange.export': ('mapgis_interchange_export', 'exchange', '跨软件互操作交接包',
                           'Export hash-bound WT/WL/WP as ArcGIS Pro or QGIS GeoPackage (GPKG), Surpac STR and drillhole CSV, CorelDRAW DXF/SVG, or GeoSciML-Lite GeoJSON.'),
    'interchange.verify': ('mapgis_interchange_verify', 'exchange', '交接包哈希与文件回读核验',
                           'Independently reopen every interchange format and check output SHA-256, feature counts and XY bounds.'),
    'provider.inspect': ('mapgis_provider_inspect', 'environment', 'MapGIS 多代际 Provider 探测',
                         'Inspect MapGIS 6.7 ABI, COM and private desktop readiness, open headless dependencies, and local MapGIS 10.x installation evidence.'),
}
_CATALOG.extend({'id': identity, 'name': title, 'module': module, 'parameters': {},
                 'validation': scope, 'validation_scope': scope, 'op_version': '1.0',
                 'execution': {'kind': 'mcp', 'tool': tool, 'backend': 'interchange' if module == 'exchange' else 'provider'}}
                for identity, (tool, module, title, scope) in _SPRINT4.items())
_BY_ID = {item['id']: item for item in _CATALOG}

# A searchable route for the existing MapPlan builtin and direct MCP tool.
# Keep the unfiltered, versioned catalog stable for its 177-entry consumers.
_BY_ID['work.copy'] = {
    'id': 'work.copy', 'name': '创建安全工作副本 / make work copy', 'module': 'files',
    'execution': {'kind': 'mcp', 'tool': 'mapgis_make_work_copy'},
    'parameters': {'source': 'Saved native WT/WL/WP', 'request_id': 'Stable request identifier'},
    'validation': 'FILE_TESTED', 'validation_scope': 'Copy the source into the project without modifying it.',
}

# Synonyms are bound to actual catalog entries. The ordered IDs favour the
# most direct operation within each concept while lexical matches still rank.
_CONCEPTS = (
    (('点文件', '线文件', '区文件', '读取文件', '几何属性', '文件信息', '读取点', 'inspect', 'file inspection'),
     ('file.inspect', 'file.features')),
    (('分页', '读要素', '读取要素', '物理记录', '物理编号', 'physical records', 'physical ids',
      'page features', 'read features'), ('file.features', 'file.inspect')),
    (('工作副本', '副本', '安全复制', '备份原件', 'work copy', 'working copy', 'safe copy'), ('work.copy',)),
    (('属性补丁', '补丁', '属性赋值', '字段赋值', '批量赋值', '修改属性', 'patch', 'update attributes',
      'field values'), ('file.patch', 'attributes.values')),
    (('差异', '文件比较', '比较', '文件对比', 'diff', 'compare files'), ('file.compare',)),
    (('面拓扑', '弧段', '共享弧', '拓扑弧', 'shared arcs', 'topology arcs', 'wp arcs'), ('topology.arcs',)),
    (('伴生', '旁车', '原生图层', 'sidecar', 'wkt2', '4528', '4549'), ('crs.modern_create', 'projection.point')),
    (('假东距', '带号混用', '图例一致性', '国标色表', '图例', '40m', 'false easting',
      'gb/t 958', 'dz/t 0179', '958', '0179', 'legend audit'), ('drc.audit',)),
    (('椭球', '类型库', 'sdk 流', 'proj60', 'ellipsoid', 'sdk flow', 'com'), ('native.sdk_flow',)),
    (('dll', 'l2', 'read_4x', 'read_5x', '投影参数', '命名 dll'), ('native.l2_probe',)),
    (('字段字典', '字段校验', '图幅校验', 'schema', 'validate sheets'), ('dbs.multisheet_validate', 'attributes.schema')),
    (('图库索引', '图库账本', 'sheet index'), ('dbs.multisheet_build',)),
    (('中点缝合', '接边报告', 'stitch', 'seam matching'), ('dbs.multisheet_edge_match',)),
    (('监督分类', 'supervised classification'), ('raster.supervised',)),
    (('组合异常', '多元素', 'multi-element'), ('geochemistry.combination',)),
    (('坐标点', '单点投影', 'project point'), ('projection.point',)),
    (('投影转换', 'reproject'), ('projection.transform', 'projection.point')),
    (('最小曲率', 'minimum curvature'), ('section.drillhole_workflow', 'geology.borehole_trajectory',
                                       'geology.section_workflow')),
    (('b过程', '拓扑造区', '造区', '线转区', '线变区', '变成区', '转成区', 'polygonize', 'polygonise'),
     ('topology.build_areas', 'vector.process', 'topology.node', 'topology.trim_dangles')),
    (('图切剖面', '剖面', 'section', 'profile'),
     ('terrain.tin_profile', 'section.drillhole_workflow', 'geology.borehole_chart', 'geology.apparent_dip', 'terrain.line_of_sight')),
    (('柱状图', '钻孔', 'borehole', 'drillhole', 'column'),
     ('geology.borehole_chart', 'geology.borehole_trajectory', 'geology.borehole_workbook')),
    (('标准分幅', '分幅', '图幅', '图框', 'sheet', 'frame'),
     ('frame.sheets', 'projection.frame', 'cartography.map_series')),
    (('化探', '异常', '地球化学', 'geochemistry', 'anomaly'),
     ('geochemistry.background', 'geochemistry.background-statistics', 'geochemistry.combination',
      'geochemistry.soil-grid', 'geochemistry.assay-qa', 'geochemistry.sediment-numbering')),
    (('动态分段', '网络', 'network', 'segmentation', 'connectivity'),
     ('network.analysis', 'native.private_control')),
    (('cgcs2000', '投影', '坐标系', 'projection', 'crs', 'epsg:4528', 'epsg:4549'),
     ('projection.transform', 'crs.modern_create', 'projection.point', 'projection.frame', 'scan.georeference')),
    (('影像融合', '遥感', 'raster', 'pansharpening', 'fusion'),
     ('raster.fusion', 'raster.processing', 'raster.supervised', 'raster.pca')),
    (('图库', 'dbs', 'library'), ('library.seams', 'native.private_control', 'style.library')),
    (('多图幅', '接边', '缝合', 'edge match', 'multisheet'),
     ('dbs.multisheet_edge_match', 'dbs.multisheet_build', 'dbs.multisheet_window', 'dbs.multisheet_validate')),
    (('窗口裁剪', '跨图幅窗口', 'window export'), ('dbs.multisheet_window',)),
    (('钻孔剖面', 'editable drillhole section'), ('geology.section_workflow', 'section.drillhole_workflow')),
    (('验证宏', 'ui macro', 'verified macro'), ('ui.verified_macro', 'ui.macro_run')),
    (('命名dll', 'l2 probe', 'projection block'), ('native.l2_probe',)),
    (('wt文件头', 'mapsuvl67', 'survey wt header'), ('native.survey_wt_normalize',)),
    (('符号库', '子图库', '色表', 'symbol', 'palette'), ('style.library', 'native.legend', 'style.annotation')),
    (('地质质检', '制图质检', '质检', 'drc', 'lvs'), ('drc.audit',)),
    (('拓扑检查', '检查拓扑', '拓扑错误', '压盖', '重叠', '缝隙', '自相交', 'overlaps', 'gaps', 'self-intersection'),
     ('drc.audit', 'topology.trim_dangles', 'topology.node')),
    (('拓扑', 'topology'), ('topology.build_areas', 'drc.audit', 'topology.node', 'topology.arcs')),
    (('shp', 'shapefile', 'geojson', 'gpkg', '格式转换', '转换格式'), ('exchange.vector', 'exchange.import')),
    (('合并图层', '图层合并', '合并文件', '合并点文件', '合并线文件', '合并区文件', 'merge layers', 'merge files'),
     ('native.append', 'library.seams')),
    (('花纹', '图案', '填充', '线型', 'pattern', 'hatch'), ('style.library', 'style.classify')),
    (('注记避让', '标注避让', '避让', 'label', 'annotation', 'pflp', 'label placement'), ('labels.place',)),
    (('视觉预览', '预览', 'preview', '热图', '像素差异', '300dpi', '300 dpi'), ('preview.render',)),
    (('飞行记录仪', '黑匣子', '脱敏', 'fdr', 'redacted evidence', 'redact'), ('fdr.export',)),
    (('安装探测', '进程兼容', '分级探测', 'abi', 'compatibility tier'), ('abi.probe',)),
    (('本机能力', '能力发现', '本机环境', 'runtime capabilities', 'available providers'),
     ('provider.inspect', 'abi.probe')),
    (('跨软件', '互操作', 'arcgis pro', 'surpac', 'coreldraw', 'qgis gpkg', 'geosciml-lite'),
     ('interchange.export',)),
    (('交接包核验', 'interchange verify', 'verify interchange'), ('interchange.verify',)),
    (('provider', 'provider 探测', '多代际', 'mapgis 10.x'), ('provider.inspect',)),
)

_EXAMPLE_HASH = 'a' * 64
_LINE_PATH = 'C:/mapgis-project/work/lines.wl'
_PROJECT_PATH = 'C:/mapgis-project/work/map.mpj'
_GEOGRAPHIC = {'definition': 'EPSG:4490', 'axis_order': 'xy'}
_PROJECTED = {'definition': 'EPSG:4549', 'axis_order': 'xy'}
_EXAMPLES = {
    'file.inspect': {'file': _LINE_PATH},
    'file.features': {'file': _LINE_PATH, 'expected_sha256': _EXAMPLE_HASH},
    'file.patch': {'file': _LINE_PATH, 'expected_sha256': _EXAMPLE_HASH, 'record_ids': [1],
                   'request_id': 'patch-01', 'style': {'color': 2}},
    'file.delete': {'file': _LINE_PATH, 'expected_sha256': _EXAMPLE_HASH, 'record_ids': [1],
                    'request_id': 'delete-01'},
    'file.compare': {'before': _LINE_PATH, 'after': 'C:/mapgis-project/work/revised.wl'},
    'topology.build_areas': {'operation_id': 'topology.polygonize', 'file': _LINE_PATH,
                             'expected_sha256': _EXAMPLE_HASH, 'request_id': 'areas-01',
                             'template': {'name': 'areas.wp', 'crs': _PROJECTED, 'map_scale': 1000},
                             'parameters': {'role_by_record': {'1': 'boundary'}}},
    'project.new': {'layers': [{'file': _LINE_PATH, 'expected_sha256': _EXAMPLE_HASH}],
                    'parameters': {'coordinate_frame': 'native'}, 'request_id': 'mpj-01'},
    'output.eps_tiff': {'file': _PROJECT_PATH, 'expected_sha256': _EXAMPLE_HASH, 'request_id': 'plot-01',
                        'view': {'native_bounds': [0, 0, 100, 100], 'paper_mm': [210, 297],
                                 'coordinate_frame': 'native'}},
    'projection.point': {'points': [[120, 30]], 'source_crs': _GEOGRAPHIC, 'target_crs': _PROJECTED},
    'frame.sheets': {'action': 'index', 'parameters': {'points': [[120, 30]], 'scale': 50000},
                     'geographic_crs': _GEOGRAPHIC},
    'native.private_control': {'action': 'policy'},
    'artifact.reconcile': {'request_id': 'artifact-01'},
    'native.reconcile': {'request_id': 'native-01'},
}


def _catalog() -> list[dict]:
    return list(_CATALOG)


@cache
def _workflow(relative: str) -> dict:
    name = Path(relative).name
    # Wheels carry the same canonical JSON via Hatch's force-include rule.
    folder = Path(__file__).with_name("workflows")
    if not folder.is_dir():
        folder = Path(__file__).resolve().parents[2] / "workflows"
    return json.loads((folder / name).read_text(encoding="utf-8"))


def _environment(root: str | Path) -> tuple[dict, Path | None, dict[str, str]]:
    path = Path(root).resolve() / 'config.local.json'
    try:
        # Path.read_text on Python 3.12 folds CRLF. Single-line UTF-8 round
        # trips exactly; preserve original line endings for multiline configs.
        text = path.read_text(encoding='utf-8')
        raw = path.read_bytes() if '\n' in text else text.encode('utf-8')
    except FileNotFoundError:
        raw = b'{}'
    return _load_environment(sha256(raw).digest(), raw)


@lru_cache(maxsize=64)
def _load_environment(digest: bytes, raw: bytes) -> tuple[dict, Path | None, dict[str, str]]:
    # Parse the very snapshot hashed above, including during atomic config replacement.
    config = json.loads(raw.decode('utf-8'))
    program = Path(config['mapgis_installation']) / 'program' if config.get('mapgis_installation') else None
    private_modules = {}
    if config.get('native_general_private_ui') is True:
        profile = Path(__file__).with_name('data') / 'private-ui-profile.json'
        modules = json.loads(profile.read_bytes())['modules']
        private_modules = {value['executable'].casefold(): key for key, value in modules.items()}
    return config, program, private_modules


def _execution(item: dict, config: dict, program: Path | None, private_modules: dict[str, str]) -> dict:
    native = item["execution"]["kind"] == "host_sky"
    exe = program / item["executable"] if native and program else None
    installed = bool(exe and exe.is_file())
    availability = ("INSTALLED_LICENCE_UNCHECKED" if installed else
                    "NOT_INSTALLED" if program else "NOT_CONFIGURED") if native else "AVAILABLE"
    if item['id'].startswith("native.") or item["execution"].get("backend") == "mapgis_native":
        availability = ("NOT_CONFIGURED" if not program else
                        "LEGACY_HOST_DISABLED" if config.get("native_backend_legacy_dep_compatibility") is not True else
                        "EXACT_BUILD_AND_LICENCE_CHECKED_PER_CALL")
    if item['id'] in {'native.private_control', 'ui.macro_run', 'ui.verified_macro'}:
        availability=('PRIVATE_UI_AUTHORIZATION_REQUIRED' if config.get('native_general_private_ui') is not True else
                      'NOT_CONFIGURED' if not program else 'EXACT_BUILD_CHECKED_PER_OPEN')
    result = {'availability': availability, 'executable_path': str(exe) if installed else None,
              'executable_by_mcp': not native,
              'licence': 'Native module access must be checked in the actual session' if native else None}
    if native:
        match = private_modules.get(item['executable'].casefold())
        if match:
            result.update(reference_execution=item['execution'],
                execution={'kind':'mcp','tool':'mapgis_private_control','module':match,
                           'backend':'mapgis_owned_private_ui','requires_observation':True},
                executable_by_mcp=True,availability='EXACT_BUILD_CHECKED_PER_OPEN' if program else 'NOT_CONFIGURED')
    return result


def example_from_schema(schema: dict) -> dict:
    """Build a required-field skeleton from a registered tool schema."""
    definitions = schema.get('$defs', {})

    def value(spec: dict, key: str = '', seen: frozenset[str] = frozenset()):
        if reference := spec.get('$ref'):
            name = reference.rsplit('/', 1)[-1]
            return value(definitions[name], key, seen | {name}) if name in definitions and name not in seen else {}
        if 'const' in spec:
            return spec['const']
        if spec.get('enum'):
            return spec['enum'][0]
        if spec.get('examples'):
            return deepcopy(spec['examples'][0])
        variants = spec.get('anyOf', spec.get('oneOf', []))
        if variants:
            return value(next((variant for variant in variants if variant.get('type') != 'null'), variants[0]), key, seen)
        kind = spec.get('type', 'object')
        if kind == 'object':
            return {field: value(spec.get('properties', {}).get(field, {}), field, seen)
                    for field in spec.get('required', [])}
        if kind == 'array':
            return [value(spec.get('items', {}), key, seen) for _ in range(min(spec.get('minItems', 0), 10))]
        if kind in {'integer', 'number'}:
            return spec.get('minimum', spec.get('exclusiveMinimum', -1) + 1)
        if kind == 'string':
            if 'sha256' in key:
                return _EXAMPLE_HASH
            if key in {'file', 'source'}:
                return _LINE_PATH
            return 'example'.ljust(spec.get('minLength', 0), '0')
        return False if kind == 'boolean' else None

    return value(schema)


def add_operation_schema(detail: dict, schema: dict) -> dict:
    detail['input_schema'] = schema
    if detail['id'] not in _EXAMPLES:
        detail['example_arguments'] = example_from_schema(schema) | operation_defaults(detail)
    return detail


def operation_defaults(item: dict) -> dict:
    defaults = {}
    for key in ('operation_id', 'operation', 'part', 'action'):
        value = item['execution'].get(key, item['parameters'].get(key))
        if isinstance(value, str) and re.fullmatch(r'[a-z][a-z0-9_]*(?:[.-][a-z0-9_]+)*', value):
            defaults[key] = value
    module = item['execution'].get('module')
    if module:
        defaults['module'] = module
    return defaults


def resolve_operation_execution(root: str | Path, operation_id: str) -> tuple[dict, dict, dict]:
    """Resolve the effective route and selectors without expanding discovery metadata."""
    item = _BY_ID.get(operation_id)
    if item is None:
        raise ValueError(f"UNKNOWN_OPERATION: {operation_id}")
    item = item | _execution(item, *_environment(root))
    return item, item['execution'], operation_defaults(item)


def describe_operation(root: str | Path, operation_id: str) -> dict:
    item, execution, defaults = resolve_operation_execution(root, operation_id)
    result = deepcopy(item)
    result.update(op_version=item.get('op_version', '1.0'),
                  coverage_scope=item.get('validation_scope', item.get('scope', 'See output_checks and parameters')),
                  version='6.7; live editor requires exact supported build')
    result['preconditions'] = result.get('preconditions') or [
        'Bind the declared inputs and check the operation-specific data and coordinate requirements.'
    ]
    if operation_id in _EXAMPLES:
        result['example_arguments'] = deepcopy(_EXAMPLES[operation_id])
    elif result['executable_by_mcp']:
        schema = input_schema(execution['tool'])
        result['example_arguments'] = (example_from_schema(schema) | defaults) if schema else {}
    else:
        result['example_arguments'] = {
            key: value if isinstance(value, (dict, list, int, float, bool)) else '<' + key + '>'
            for key, value in result['parameters'].items()
        }
    if item.get("workflow"):
        result["workflow_knowledge"] = deepcopy(_workflow(item["workflow"]))
    return result


_WORDS = re.compile(r'[a-z0-9]+(?:[._-][a-z0-9]+)*|[\u3400-\u9fff]+')
_PARTS = re.compile(r'[._-]')
_STOP = {'mapgis', 'the', 'and', 'or', 'of', 'for', 'to', 'with', 'in', 'on', 'an', 'is', 'a'}
# Boundary checks prevent accidental Latin substring matches (COM in compare).
# Han text can be adjacent to an identifier or contain multiple concepts.
_ALIASES = tuple((re.compile('|'.join(
    (r'(?<![a-z0-9])' if alias[0].isascii() else '') + re.escape(alias) +
    (r'(?![a-z0-9])' if alias[-1].isascii() else '')
    for alias in sorted(aliases, key=len, reverse=True))), targets)
    for aliases, targets in _CONCEPTS)


def _tokens(text: str):
    for token in _WORDS.findall(text):
        if token.isascii():
            yield token
            if _PARTS.search(token):
                yield from _PARTS.split(token)
        else:
            yield token
            for i in range(len(token) - 1):
                yield token[i:i+2]


@cache
def _index():
    """Inverted postings with field boosts and bounded inverse document frequency."""
    postings = {}
    for identity, item in _BY_ID.items():
        fields = ((item['name'], 11), (identity, 10), (item['execution'].get('tool', ''), 7),
                  (item['module'], 6), (json.dumps(item, ensure_ascii=False), 2))
        for text, weight in fields:
            for word in set(_tokens(text.casefold())) - _STOP:
                if len(word) > 1:
                    postings.setdefault(word, {}).setdefault(identity, weight)
    for rows in postings.values():
        rarity = min(2.0, 0.5 + 0.4 * log1p(len(_BY_ID) / len(rows)))
        for identity, weight in rows.items():
            rows[identity] = weight * rarity
    return postings


def _rank(phrase: str) -> dict[str, float]:
    scores = {}
    cooccurrence = {}
    for pattern, targets in _ALIASES:
        match = pattern.search(phrase)
        if match:
            # Count a concept once even when the user supplies several synonyms.
            boost = 65 + min(len(match[0]), 12) + 12 * (match[0] == phrase)
            for rank, identity in enumerate(targets):
                scores[identity] = scores.get(identity, 0) + boost - 7 * rank
                cooccurrence[identity] = cooccurrence.get(identity, 0) + 1

    index = _index()
    terms = set(_WORDS.findall(phrase))
    fuzzy = {}
    for term in sorted(set(_tokens(phrase)) - _STOP):
        for identity, weight in index.get(term, {}).items():
            if not term.isascii() and term not in terms:
                # Overlapping character pairs are weak evidence, not independent words.
                fuzzy[identity] = min(8, fuzzy.get(identity, 0) + (2 if weight >= 6 else 1))
            else:
                scores[identity] = scores.get(identity, 0) + weight
                cooccurrence[identity] = cooccurrence.get(identity, 0) + 1
    for identity, value in fuzzy.items():
        if identity in scores or value >= 3:
            scores[identity] = scores.get(identity, 0) + value
    for identity in scores:
        matches = cooccurrence.get(identity, 0)
        scores[identity] += 24 * min(3, max(0, matches - 1))
        if phrase == identity or phrase == _BY_ID[identity]['execution'].get('tool'):
            scores[identity] += 1000
        elif phrase in _BY_ID[identity]['name'].casefold():
            scores[identity] += 15
    return scores


def find_operations(root: str | Path, query: str = "", module: str | None = None, limit: int | None = None) -> dict:
    if limit is not None and (type(limit) is not int or limit < 0):
        raise ValueError('INVALID_LIMIT: limit must be a nonnegative integer')
    phrase = ' '.join(normalize('NFKC', query).casefold().split())
    if phrase:
        scores = _rank(phrase)
        matches = [(scores[item['id']], item) for item in _BY_ID.values()
                   if (not module or item['module'] == module) and scores.get(item['id'], 0) >= 3]
        matches.sort(key=lambda pair: pair[0], reverse=True)
    else:
        matches = [(0, item) for item in _CATALOG if not module or item['module'] == module]
    config, program, private_modules = _environment(root)
    results = []
    for _, item in matches[:limit]:
        execution = _execution(item, config, program, private_modules)
        results.append({key: item[key] for key in ('id', 'name', 'module', 'validation')} |
                       {key: execution[key] for key in ('availability', 'executable_by_mcp')})
    result = {'operations': results, 'count': len(results),
              'status_note': 'DISCOVERED describes a task and its native help; it does not claim execution or licence availability.'}
    if limit is not None:
        result['total'] = len(matches)
    if phrase and not matches:
        result['note'] = 'Nothing matches. Try other words, or leave query and module out to list every operation.'
    return result
