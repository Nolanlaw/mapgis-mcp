"""Cross-module Phase 4 contracts on synthetic, task-owned files.

The architecture scan is independent of the developer's audit script. Native
process seams are instrumented only for no-spawn and concurrency assertions.
"""
from __future__ import annotations

import ast
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, nullcontext
from importlib.util import resolve_name
import json
import os
from pathlib import Path
import sqlite3
from statistics import median
import struct
import subprocess
import sys
from threading import Barrier, Event
from time import perf_counter, time
from types import SimpleNamespace
from unittest.mock import patch

import geopandas as gpd
import networkx as nx
import numpy as np
import psutil
from pymapgis import Writer, writer
from pyproj import CRS, Transformer
import pytest
import shapely
from shapely.geometry import LineString, Point, Polygon, box, mapping

from mapgis_agent import dbs_multisheet as dbs, drc, exchange, map_plan, snapshot, topology
from mapgis_agent import native_backend as backend, worker_pool
from mapgis_agent.core import Bridge, clear_native_cache
from mapgis_agent.creation import prepare_creation, prepare_modern_crs_creation
from mapgis_agent.crs_contract import read_crs_sidecar, sidecar_path
from mapgis_agent.deletion import prepare_deletion
from mapgis_agent.features import prepare_file_operation
from mapgis_agent.foundation import BridgeError, CACHE_MANAGER, file_sha256, sha
from mapgis_agent.map_sheets import map_sheets
from mapgis_agent.operations import describe_operation
from mapgis_agent.providers import MapGIS67Provider
from mapgis_agent.snapshot import read_snapshot
from mapgis_agent.spatial_index import TwoLevelSpatialIndex


ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
PYTHON = [sys.executable, "-s", "-B", "-X", "utf8"]
LOCAL = dict(kind="local", name="Synthetic metres", unit="metre", axis_order="xy",
             reference_sha256="a" * 64)
ZONE = dict(definition="EPSG:4528", axis_order="xy")
GEOGRAPHIC = dict(definition="EPSG:4490", axis_order="xy")


def _cc(function):
    branches = (ast.If, ast.For, ast.AsyncFor, ast.While, ast.ExceptHandler,
                ast.With, ast.AsyncWith, ast.IfExp, ast.match_case)
    score = 1
    for node in ast.walk(function):
        if isinstance(node, branches):
            score += 1
        elif isinstance(node, ast.BoolOp):
            score += len(node.values) - 1
        elif isinstance(node, ast.comprehension):
            score += 1 + len(node.ifs)
    return score


def _imports(node, package, modules):
    if isinstance(node, ast.Import):
        return {alias.name for alias in node.names} & modules
    base = resolve_name("." * node.level + (node.module or ""), package)
    targets = {base} if node.module else set()
    for item in node.names:
        qualified = base + "." + item.name
        targets.add(qualified if qualified in modules else base)
    return targets & modules


def test_production_architecture():
    package = SRC / "mapgis_agent"
    paths = {}
    for path in package.rglob("*.py"):
        parts = path.relative_to(SRC).with_suffix("").parts
        name = ".".join(parts[:-1] if path.stem == "__init__" else parts)
        paths[name] = path
    graph = nx.DiGraph()
    graph.add_nodes_from(paths)
    highest = (0, "", 0)
    for name, path in paths.items():
        parent = name if path.stem == "__init__" else name.rpartition(".")[0]
        source = path.read_text(encoding="utf-8-sig")
        for node in ast.walk(ast.parse(source, filename=str(path))):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                highest = max(highest, (_cc(node), f"{name}.{node.name}", node.lineno))
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                for target in _imports(node, parent, paths.keys()) - {name}:
                    graph.add_edge(name, target)
    cycles = [sorted(s) for s in nx.strongly_connected_components(graph) if len(s) > 1]
    assert not cycles, cycles
    assert graph.in_degree("mapgis_agent.core") < 60
    assert graph.in_degree("mapgis_agent.raster") <= 32
    assert len(paths["mapgis_agent.server"].read_text(encoding="utf8").splitlines()) <= 200
    assert highest[0] <= 55, highest


def test_foundation_import_without_site_packages():
    code = """
import sys, json
sys.path.insert(0, sys.argv[1])
import mapgis_agent.foundation as foundation
assert foundation.sha(b"") and foundation.UnifiedCacheManager
print(json.dumps(sorted(sys.modules)))
"""
    imported = json.loads(subprocess.check_output(
        [sys.executable, "-I", "-S", "-B", "-X", "utf8", "-c", code, str(SRC)], timeout=15))
    heavy = set("numpy pandas shapely geopandas pymapgis mcp psutil cv2 scipy rasterio pyogrio "
                "pyproj pyvips numba ezdxf openpyxl networkx pydantic".split())
    assert not heavy.intersection(imported)
    assert "mapgis_agent.core" not in imported


def _points(path, count, **fields):
    rows = np.arange(count)
    frame = gpd.GeoDataFrame({"ID": rows + 1, **fields}, geometry=shapely.points(rows, rows + 2))
    Writer(frame, make_valid=False).to_file(path)
    return path


def _binding(path):
    return {"file": str(path), "expected_sha256": file_sha256(path)}


def _create(bridge, name, geometries, crs=ZONE, *, key="seed", scale=1000):
    features = []
    for i, geom in enumerate(geometries, 1):
        attrs = {"ID": i, "code": "ROCK_000"}
        if geom.geom_type == "Polygon":
            attrs.update(AREA=geom.area, PERIMETER=geom.length)
        features.append(dict(type="Feature", id=str(i), properties=attrs, geometry=mapping(geom)))
    create = prepare_creation if crs == LOCAL else prepare_modern_crs_creation
    create(bridge, dict(type="FeatureCollection", features=features),
           dict(name=name, map_scale=scale, crs=crs), key)
    return Path(bridge.apply(key)["output"])


def _delete(bridge, source, ids, key):
    return prepare_deletion(bridge, str(source), file_sha256(source), ids, key)


def test_p0_01_n01_extra_deleted_row_outside_display_limit(tmp_path):
    bridge = Bridge(tmp_path)
    path = _points(tmp_path / "work/in.wt", 1003)
    requested = list(range(1, 1001))
    args = {"record_ids": requested}
    _delete(bridge, path, requested, "right")
    good = Path(bridge.apply("right")["output"])
    assert backend._validate(path, good, "feature.delete", args)[0] == good.read_bytes()
    _delete(bridge, path, requested + [1001], "extra")
    bad = Path(bridge.apply("extra")["output"])
    comparison = backend.compare_native_files(str(path), str(bad), limit=1000)
    assert comparison["removed_ids"] == requested
    assert comparison["counts"]["removed"] == 1001 and comparison["ids_truncated"]["removed"]
    with pytest.raises(BridgeError, match="NATIVE_RESULT_DIFF: deletion mismatch"):
        backend._validate(path, bad, "feature.delete", args)


def _measures(path, expected):
    saved = read_snapshot(path)
    geom, = saved.geometries
    assert geom.equals(expected)
    for key, value in (("AREA", expected.area), ("PERIMETER", expected.length)):
        assert saved.attr_columns_data[key] == pytest.approx((value,), abs=1e-6)
    return saved


@pytest.mark.parametrize("op,params", [
    ("overlay.clip", {"mask": mapping(box(0, 0, 12, 9))}),
    ("geometry.simplify", {"tolerance": 2}),
    ("geometry.buffer", {"distance": 2, "quad_segs": 16}),
])
def test_p0_02_saved_geometry_measures(tmp_path, op, params):
    bridge = Bridge(tmp_path)
    original = Polygon([(0, 0), (20, 0), (20, 10), (10, 11), (0, 10)])
    source = _create(bridge, "unit.wp", [original], LOCAL)
    expected = {"overlay.clip": box(0, 0, 12, 9), "geometry.simplify": box(0, 0, 20, 10),
                "geometry.buffer": original.buffer(2, quad_segs=16)}[op]
    prepare_file_operation(bridge, op, str(source), file_sha256(source),
                           dict(name="out.wp", map_scale=1000, crs=LOCAL), params, "edit")
    assert expected.area != original.area and expected.length != original.length
    _measures(Path(bridge.apply("edit")["output"]), expected)


@pytest.fixture
def atlas(tmp_path):
    bridge = Bridge(tmp_path)
    points = [(119.125, 26.08), (119.375, 26.08)]
    codes = map_sheets("index", dict(points=points, scale=50000), GEOGRAPHIC)["sheets"]
    transform = Transformer.from_crs(4490, 4528, always_xy=True)
    sheets, origins = [], []
    for i, (code, point) in enumerate(zip(codes, points, strict=True)):
        x, y = map(round, transform.transform(*point))
        origins.append((x, y))
        layers = {}
        for kind, geoms in {
            "wt": [Point(x + 1, y + 1)], "wl": [LineString([(x, y), (x + 20, y)])],
            "wp": [box(x + dx, y, x + dx + 20, y + 18) for dx in (0, 30)],
        }.items():
            path = _create(bridge, f"sheet{i}.{kind}", geoms, key=f"s{i}-{kind}", scale=50000)
            layers[kind] = _binding(path)
        sheets.append({"sheet_id": code["code"], "layers": layers})
    return dbs.build_multisheet_library(tmp_path, "atlas", sheets), sheets, origins


def test_p0_02_dbs_clip_and_stale_drc(tmp_path, atlas):
    x, y = atlas[2][0]
    bounds = [x, y, x + 12, y + 17]
    dbs.export_multisheet_window(tmp_path, "atlas", bounds, "work/clip")
    output = tmp_path / "work/clip/window.wp"
    clipped = _measures(output, box(*bounds))
    assert drc.run_drc_audit([output])["summary"]["passed"]
    # Restore the pre-clip area in the physical row. No stale sidecar can mask the DRC result.
    raw = bytearray(clipped.blob)
    table = topology._attribute_table(raw, clipped.sections, 9)
    area = next(f for f in table["fields"] if f.name == "AREA")
    struct.pack_into("<d", raw, table["data"] + table["width"] + area.offset, 360.)
    stale = tmp_path / "stale.wp"
    stale.write_bytes(raw)
    report = drc.run_drc_audit([stale])
    assert report["summary"]["passed"] is False
    finding, = [v for v in report["violations"] if v["rule_id"] == "DRC_DERIVED_ATTRIBUTE_STALE"]
    assert (finding["severity"], finding["stored_value"], finding["geometry_value"]) == ("ERROR", 360, 204)


def _check_crs(path):
    contract, crs = read_crs_sidecar(path)
    assert contract["file_sha256"] == file_sha256(path)
    assert crs.to_epsg() == 4528


def _atomic_apply(bridge, receipt, monkeypatch):
    output = Path(receipt["output"])
    rename = os.replace
    published = []

    def observe(staged, target):
        if Path(target) == output.parent:
            assert not output.parent.exists()
            candidate = Path(staged) / output.name
            _check_crs(candidate)
            assert file_sha256(candidate) == receipt["candidate_sha256"]
            published.append(file_sha256(sidecar_path(candidate)))
        rename(staged, target)

    with monkeypatch.context() as context:
        context.setattr(os, "replace", observe)
        applied = bridge.apply(receipt["id"])
    assert applied["state"] == "APPLIED"
    _check_crs(output)
    assert published == [file_sha256(sidecar_path(output))] == [applied["sidecar_sha256"]]
    return output


@pytest.mark.parametrize("kind", ["wt", "wl", "wp"])
def test_p0_03_crs_through_patch_deletion_and_exchange(tmp_path, monkeypatch, kind):
    bridge = Bridge(tmp_path)
    y = 2_900_000
    geometries = [{"wt": Point(x, y), "wl": LineString([(x, y), (x + 10, y + 5)]),
                   "wp": box(x, y, x + 10, y + 5)}[kind] for x in (40_500_000, 40_500_100)]
    source = _create(bridge, "map." + kind, geometries)
    patched = _atomic_apply(bridge, bridge.prepare(str(source), file_sha256(source), [1], "patch",
                                                  attributes={"code": "EDITED"}), monkeypatch)
    deleted = _atomic_apply(bridge, _delete(bridge, patched, [2], "delete"), monkeypatch)
    assert read_snapshot(source).ids == read_snapshot(patched).ids == (1, 2)
    assert read_snapshot(deleted).ids == (1,)
    assert read_snapshot(deleted).row_attributes(0)["code"] == "EDITED"
    for driver in ("SHP", "GPKG"):
        result = exchange.export_vector(**_binding(deleted), output_directory=str(tmp_path / "work" / driver),
                                        driver=driver)
        file = Path(result["exported_file"])
        frame = gpd.read_file(file, engine="pyogrio")
        assert frame.crs.to_epsg() == 4528 and frame.geometry.item().equals(geometries[0])
        if driver == "SHP":
            proj = CRS.from_wkt(file.with_suffix(".prj").read_text(encoding="utf8"))
            assert proj.equals(CRS.from_epsg(4528), ignore_axis_order=True)
        else:
            with closing(sqlite3.connect(file)) as db:
                assert db.execute("SELECT srs_id FROM gpkg_geometry_columns").fetchall() == [(4528,)]
                assert db.execute("SELECT organization, organization_coordsys_id FROM gpkg_spatial_ref_sys "
                                  "WHERE srs_id=4528").fetchone() == ("EPSG", 4528)


def _copy_plan(source):
    return {"plan_id": "wave", "crs": "LOCAL", "unit": "local", "scale": 1000, "nodes": [
        {"id": "copy", "op": "work.copy", "inputs": [
            {"role": "file", "source_file": str(source), "expected_sha256": file_sha256(source)}]},
        {"id": "next", "op": "work.copy", "inputs": [
            {"role": "file", "from_node": "copy", "output_key": "file"}]},
    ]}


@pytest.mark.parametrize("reference", ["EPSG:4528", "EPSG:4549"])
def test_p0_03_mapplan_audit_gate(tmp_path, reference):
    source = _create(Bridge(tmp_path), "site.wt", [Point(40_500_000, 2_900_000)])
    spec = _copy_plan(source)
    spec.update(crs="EPSG:4528", unit="m")
    spec["nodes"][1].update(id="edit", op="file.patch", params={"record_ids": [1], "attributes": {"code": "B"}})
    spec["nodes"].append(dict(id="audit", op="drc.audit", params={"reference_crs": reference},
                              inputs=[dict(role="layer", from_node="edit", output_key="file")]))
    engine = map_plan.MapPlanEngine(tmp_path)
    folder = engine.directory / "wave"
    if reference == "EPSG:4528":
        state = engine.apply(spec)
        assert state["status"] == "COMPLETE"
        report = json.loads(Path(state["completed"]["audit"]["paths"]["report"]).read_bytes())
        assert report["summary"]["passed"] and report["files"][0]["crs"]["epsg"] == 4528
    else:
        spec["nodes"].append(dict(id="after", op="work.copy",
                                  inputs=[dict(role="report", from_node="audit", output_key="report")]))
        with pytest.raises(BridgeError, match="PLAN_AUDIT_FAILED"):
            engine.apply(spec)
        state = json.loads((folder / "state.json").read_bytes())
        assert state["status"] == "INTERRUPTED" and state["interruption"]["node"] == "audit"
        assert state["interruption"]["code"] == "PLAN_AUDIT_FAILED" and not (folder / "runs/after").exists()
        with pytest.raises(BridgeError, match="PLAN_AUDIT_FAILED"):
            engine.resume("wave")
    for step, code in (("copy", "ROCK_000"), ("edit", "B")):
        path = Path(state["completed"][step]["paths"]["file"])
        _check_crs(path)
        assert read_snapshot(path).row_attributes(0)["code"] == code


def test_p0_04_geographic_coordinates_relabelled_as_projected(tmp_path):
    bridge = Bridge(tmp_path)
    path = _create(bridge, "site.wt", [Point(119, 26)], GEOGRAPHIC)
    template = dict(name="bad.wt", map_scale=1000,
                    crs=dict(definition="EPSG:4549", axis_order="xy", crs_delivery_mode="dual_sidecar"))
    with pytest.raises(BridgeError, match="CRS_MISMATCH"):
        prepare_file_operation(bridge, "overlay.clip", str(path), file_sha256(path), template,
                               {"mask": mapping(box(118, 25, 120, 27))}, "bad")
    assert read_snapshot(path).effective_crs.to_epsg() == 4490


@pytest.mark.parametrize("raw", [b"abc\xffX", "层Q₄尾".encode("gb18030")], ids=["invalid-gbk", "gb18030"])
def test_p0_05_strict_encoding_reports_physical_position(tmp_path, raw):
    path = _points(tmp_path / "name.wt", 2, NAME=["stable", "replace_here"])
    data = bytearray(path.read_bytes())
    start = data.index(b"replace_here")
    data[start:start + 12] = raw.ljust(12, b"\0")
    path.write_bytes(data)
    with pytest.raises(UnicodeDecodeError) as err:
        raw.decode("gbk")
    with pytest.raises(BridgeError, match=f"ATTRIBUTE_ENCODING_ERROR: record=2 field=NAME offset={start + err.value.start} "
                                         f"raw_hex={raw.hex()}"):
        read_snapshot(path)
    if b"\xff" not in raw:
        restored = read_snapshot(path, encoding_policy="gb18030")
        assert restored.row_attributes(1)["NAME"] == raw.decode("gb18030")
        with pytest.raises(BridgeError, match="ATTRIBUTE_ENCODING_ERROR"):
            read_snapshot(path)


def test_p0_06_corrupt_dbs_index_falls_back_without_loss(tmp_path, atlas):
    info, _, origins = atlas
    path = Path(info["spatial_index"])
    bounds = [min(x for x, _ in origins) - 1, min(y for _, y in origins) - 1,
              max(x for x, _ in origins) + 51, max(y for _, y in origins) + 19]
    valid = dbs.export_multisheet_window(tmp_path, "atlas", bounds, "work/indexed")
    assert valid["record_counts"] == {"wt": 2, "wl": 2, "wp": 4}
    with TwoLevelSpatialIndex.open(path) as idx:
        assert idx.verify_ledger("atlas", info["index_sha256"])
    with closing(sqlite3.connect(path)) as db, db:
        assert db.execute("DELETE FROM feature_rtree WHERE id=1").rowcount == 1
        assert db.execute("SELECT count(*) FROM feature_rtree").fetchone() == (7,)
    with TwoLevelSpatialIndex.open(path) as idx:
        assert not idx.verify_ledger("atlas", info["index_sha256"])
    with patch.object(dbs, "_read_layer", wraps=dbs._read_layer) as decode:
        recovered = dbs.export_multisheet_window(tmp_path, "atlas", bounds, "work/scan")
    assert decode.call_count == 6 and all("rows" not in call.kwargs for call in decode.call_args_list)
    for key in ("record_counts", "lineage", "source_row_indices"):
        assert recovered[key] == valid[key]
    for kind in valid["record_counts"]:
        name = "window." + kind
        assert (tmp_path / "work/indexed" / name).read_bytes() == (tmp_path / "work/scan" / name).read_bytes()


def test_p0_07_first_publisher_epoch_preempted(tmp_path, monkeypatch):
    source = tmp_path / "first.txt"
    source.write_bytes(b"first publication")
    spec = _copy_plan(source)
    engine = map_plan.MapPlanEngine(tmp_path)
    ledger = tmp_path / "evidence/commands.sqlite3"
    assert not ledger.exists()
    publish = engine._publish
    observed = []

    def preempt(state, cache, folder, epoch):
        if state["status"] == "COMPLETE":
            assert ledger.exists() and epoch == 0
            observed.append(executor.submit(lambda: Bridge(tmp_path).advance_epoch()).result(timeout=10))
        return publish(state, cache, folder, epoch)

    with ThreadPoolExecutor(1) as executor, monkeypatch.context() as context:
        context.setattr(engine, "_publish", preempt)
        with pytest.raises(BridgeError, match="STALE_PUBLISHER_EPOCH"):
            engine.apply(spec, expected_epoch=0)
    assert observed == [1] and Bridge(tmp_path).current_epoch() == 1
    state = json.loads((engine.directory / "wave/state.json").read_bytes())
    assert state["status"] == "RUNNING"
    with pytest.raises(BridgeError, match="STALE_PUBLISHER_EPOCH"):
        engine.resume("wave", expected_epoch=0)
    resumed = engine.resume("wave", expected_epoch=1)
    assert resumed["status"] == "COMPLETE" and resumed["publisher_epoch"] == 1


def test_p0_08_wp_65536_independent_nodes_rejected_before_write(tmp_path):
    n = np.arange(65536)
    x, y = (n % 256) * 3, (n // 256) * 3
    frame = gpd.GeoDataFrame({"ID": n}, geometry=shapely.box(x, y, x + 1, y + 1))
    output = tmp_path / "overflow.wp"
    with pytest.raises(ValueError, match=r"NATIVE_NODE_LIMIT_EXCEEDED: WP unique nodes \(65536\).*65535"):
        Writer(frame, make_valid=False).to_file(output)
    assert not output.exists()


def test_p0_09_mutable_segments_match_native_bytes(monkeypatch):
    # Track allocations in this encoder only, and compare against an independent
    # little-endian scalar layout including blank records, flags and FILETIME.
    allocated = []

    def buffer(size):
        data = bytearray(size)
        allocated.append(data)
        return data

    stamp = 133_456_789_123_456_789
    monkeypatch.setattr(writer, "_filetime_now", lambda: stamp)
    monkeypatch.setattr(writer, "bytearray", buffer, raising=False)
    lines = gpd.GeoDataFrame(geometry=[LineString([(-2, 3), (1, 0)]), LineString([(4, -1), (6, 7)])])
    params = gpd.GeoDataFrame({"layer": [5, 356]})
    actual = writer._encode_line_aux(lines, params, factor=2)
    nodes = bytes(24) + struct.pack("<2i16x2i16x", 1, 2, 3, 4)
    meta = struct.pack("<Q4xII372x", stamp, 387, 1)
    boxes = struct.pack("<12d", -4, -2, 12, 14, -4, 0, 2, 6, 8, -2, 12, 14)
    flags = struct.pack("<3I", 0x10000, 0x10005, 0x10064)
    assert actual == (nodes, bytes(55), meta, boxes, flags)
    assert all(section in allocated for section in (nodes, meta, boxes, flags))
    allocated.clear()
    polygons = gpd.GeoDataFrame(geometry=[box(-2, 0, 1, 3), box(4, -1, 6, 7)])
    labels = writer._encode_polygon_label_boxes(polygons, factor=2)
    assert labels == struct.pack("<I28x8d", 3086, -4, 0, 2, 6, 8, -2, 12, 14)
    assert labels in allocated


def test_p0_10_cold_hybrid_time_rss_schema(tmp_path):
    # Time venv launch through construction. The interpreter can have a
    # different PID from the Windows venv launcher. Sample it before list_tools.
    code = """
import os, sys
sys.path.insert(0, sys.argv[1])
from mapgis_agent.server import build_server
server = build_server(sys.argv[2], "hybrid")
print(os.getpid(), flush=True)
input()
import asyncio
from mcp.types import ListToolsResult
tools = asyncio.run(server.list_tools())
payload = ListToolsResult(tools=tools).model_dump_json(by_alias=True, exclude_none=True)
print(len(tools), len(payload.encode("utf8")))
"""
    samples = []
    for _ in range(3):
        start = perf_counter()
        with subprocess.Popen([*PYTHON, "-c", code, str(SRC), str(tmp_path)], stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf8") as child:
            try:
                pid = child.stdout.readline()
                ms = (perf_counter() - start) * 1000
                assert pid, child.stderr.read()
                rss = psutil.Process(int(pid)).memory_info().rss / 2**20
                out, err = child.communicate("\n", timeout=20)
            finally:
                if child.poll() is None:
                    child.kill()
                    child.wait()
        assert child.returncode == 0, err
        count, size = map(int, out.split())
        assert count == 21 and 0 < size <= 13000
        samples.append((ms, rss, size))
    print("hybrid (ms, MiB, bytes)", samples)
    assert median(s[0] for s in samples) <= 5000 and max(s[1] for s in samples) <= 75, samples


def test_p0_10_stdio_lossless_compact_result(tmp_path, monkeypatch):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client import stdio
    from mcp.types import CallToolResult
    from pydantic_core import to_json

    source = _points(tmp_path / "sites.wt", 24, NAME=["灰岩"] * 24)
    receive, chunks = stdio.TextReceiveStream, []

    async def tap(*args, **kwargs):
        async for chunk in receive(*args, **kwargs):
            chunks.append(chunk)
            yield chunk

    monkeypatch.setattr(stdio, "TextReceiveStream", tap)
    params = StdioServerParameters(command=sys.executable, args=[
        *PYTHON[1:], str(ROOT / "scripts/launch_mcp.py"), "--root", str(tmp_path), "--surface", "hybrid"])

    async def call():
        async with stdio.stdio_client(params) as streams, ClientSession(*streams) as client:
            await client.initialize()
            assert len((await client.list_tools()).tools) == 21
            chunks.clear()
            response = await client.call_tool("mapgis_read_features", _binding(source))
            return response, "".join(chunks).encode("utf8")

    response, raw = asyncio.run(asyncio.wait_for(call(), timeout=30))
    assert isinstance(response, CallToolResult) and not response.isError
    frame = json.loads(raw)
    payload = response.structuredContent
    assert len(payload["collection"]["features"]) == 24 and "灰岩" in response.content[0].text
    assert frame["result"]["structuredContent"] == json.loads(response.content[0].text) == payload
    assert raw == to_json(frame) + b"\n"
    # Measure the same JSON-RPC envelope, with the SDK's original text rendering.
    frame["result"]["content"] = [{"type": "text", "text": json.dumps(payload, indent=2)}]
    baseline = len(to_json(frame)) + 1
    print("stdio bytes (compact, original)", len(raw), baseline)
    assert len(raw) * 5 <= baseline * 4


def test_p0_11_configured_read_only_probe_forbids_popen(tmp_path, monkeypatch):
    # An enabled but absent synthetic daemon would trigger an accidental launch.
    program = tmp_path / "program"
    program.mkdir()
    dll = program / "bas60.dll"
    image = bytearray(160)
    struct.pack_into("<2s58xI4sH", image, 0, b"MZ", 64, b"PE\0\0", 0x14C)
    dll.write_bytes(image)
    monkeypatch.setitem(backend.PROFILE, "bas60.dll", file_sha256(dll))
    daemon = tmp_path / "DogServer67.exe"
    daemon.write_bytes(b"MZ")
    config = dict(mapgis_installation=str(tmp_path), native_backend_legacy_dep_compatibility=True,
                  license_server_executable=str(daemon), auto_start_license_server=True)
    (tmp_path / "config.local.json").write_text(json.dumps(config), encoding="utf8")
    monkeypatch.setattr(backend, "_find_running_license_server", lambda path: None)
    with patch.object(subprocess, "Popen", side_effect=AssertionError("read-only probe spawned a process")) as spawn:
        probe = MapGIS67Provider().probe(tmp_path)
        assert probe["capabilities"]["native_saved_file"]["configuration_enabled"] is True
        assert backend.backend_configuration(tmp_path)[1] == dll
        spawn.assert_not_called()


def test_chaos_1_same_size_and_mtime_rewrite(tmp_path):
    config = tmp_path / "config.local.json"
    binary = tmp_path / "worker.bin"
    disabled = b'{"mapgis_installation":"local","native_backend_legacy_dep_compatibility":false}'
    config.write_bytes(disabled)
    binary.write_bytes(bytes(65536) + b"a" + bytes(65536))
    changed = bytes(65536) + b"b" + bytes(65536)
    previous = backend._file_version(binary)
    assert backend._binary_profile(*previous)[0] == file_sha256(binary)
    assert describe_operation(tmp_path, "native.workspace")["availability"] == "LEGACY_HOST_DISABLED"
    for path, new in ((config, disabled.replace(b"false", b"true ")),
                      (binary, changed)):
        stat = path.stat()
        path.write_bytes(new)
        os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        assert (path.stat().st_mtime_ns, path.stat().st_size) == (stat.st_mtime_ns, stat.st_size)
    assert backend._file_version(binary) == previous
    assert backend._binary_profile(*previous)[0] == sha(changed)
    assert worker_pool._binary_identity(binary)[1] == sha(changed)
    assert describe_operation(tmp_path, "native.workspace")["availability"] == "EXACT_BUILD_AND_LICENCE_CHECKED_PER_CALL"


def test_chaos_2_fsynced_journal_survives_abrupt_process_exit(tmp_path):
    source = tmp_path / "sites.txt"
    source.write_bytes(b"geology")
    spec = _copy_plan(source)
    journal = tmp_path / "work/plans/wave/journal.jsonl"
    code = """
import json, os, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from mapgis_agent import map_plan
journal = Path(sys.argv[3])
fsync, append = os.fsync, map_plan._append_journal
def trace(fd):
    fsync(fd)
    if journal.exists() and os.path.samestat(os.fstat(fd), journal.stat()):
        print(os.fstat(fd).st_size, flush=True)
def crash(folder, entry):
    append(folder, entry)
    if entry["node_id"] == "copy":
        os._exit(73)
os.fsync = trace
map_plan._append_journal = crash
map_plan.apply(json.load(sys.stdin), root=sys.argv[2], expected_epoch=0)
"""
    child = subprocess.run([*PYTHON, "-c", code, str(SRC), str(tmp_path), str(journal)],
                           input=json.dumps(spec), capture_output=True, encoding="utf8", timeout=25)
    assert child.returncode == 73, child.stderr
    assert int(child.stdout) == journal.stat().st_size > 0
    assert json.loads(journal.read_bytes())["node_id"] == "copy"
    resumed = map_plan.resume("wave", root=tmp_path, expected_epoch=0)
    assert resumed["status"] == "COMPLETE" and resumed["reused_nodes"] == ["copy"]
    assert resumed["executed_nodes"] == ["next"] and not journal.exists()
    assert Path(resumed["completed"]["next"]["paths"]["file"]).read_bytes() == source.read_bytes()


def test_chaos_3_rebuild_with_live_reader(tmp_path):
    path = tmp_path / "sheet.spatial.sqlite3"

    def build(record):
        data = bytes([record])
        source = _points(tmp_path / f"points{record}.wt", record)
        layer = {**_binding(source), "geometries": [Point(i, i + 2) for i in range(record)],
                 "record_ids": list(range(1, record + 1))}
        return TwoLevelSpatialIndex.build(path, "sheet", sha(data), [{"sheet_id": "one", "layers": {"wt": layer}}])

    first = build(1)
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as reader:
        query = "SELECT record_id FROM feature_rtree ORDER BY record_id"
        assert reader.execute(query).fetchall() == [(1,)]
        second = build(2)
        assert first["db_sha256"] != second["db_sha256"]
        assert reader.execute(query).fetchall() == [(1,)]
        with TwoLevelSpatialIndex.open(path) as latest:
            assert latest.verify_ledger("sheet", sha(b"\x02"))
            assert not latest.verify_ledger("sheet", sha(b"\x01"))
            assert latest.path == Path(second["index_db"])
            if os.name == "nt":
                assert latest.path != path and path.with_suffix(".ptr").is_file()
            assert sum(latest.layer_counts().values()) == 2


def test_chaos_4_wal_cas_racing_apply_and_inline_history(tmp_path):
    bridge = Bridge(tmp_path)
    source = _points(tmp_path / "work/large.wt", 100)
    # Valid native sections followed by inert padding keep the WAL test small and fast.
    before = source.read_bytes().ljust(2 * 1024**2, b"\0")
    source.write_bytes(before)
    barrier = Barrier(4, timeout=10)

    def commit(_):
        barrier.wait()
        return bridge.apply("once", expected_epoch=0)

    with bridge.connect() as db:
        assert db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        db.execute("BEGIN")
        assert db.execute("SELECT count(*) FROM commands").fetchone()[0] == 0
        prepared = bridge.prepare(str(source), sha(before), [1], "once", attributes={"ID": 777})
        with ThreadPoolExecutor(4) as executor:
            replies = list(executor.map(commit, range(4)))
        assert 0 < Path(str(bridge.db_path) + "-wal").stat().st_size < len(before)
    assert sum(not r["reconciled_existing_output"] for r in replies) == 1
    assert {r["state"] for r in replies} == {"APPLIED"}
    output = Path(prepared["output"])
    after = output.read_bytes()
    assert sha(after) == prepared["candidate_sha256"] != sha(before)
    assert read_snapshot(output).row_attributes(0)["ID"] == 777
    legacy = tmp_path / "deliverables/history/old.wt"
    with bridge.connect() as db:
        row, = db.execute("SELECT before_blob,after_blob FROM commands").fetchall()
        assert tuple(row) == tuple(b"CAS:" + sha(data).encode() for data in (before, after))
        assert bridge._read_command_blobs(row) == (before, after)
        receipt = dict(id="legacy", source=str(source), output=str(legacy), kind="PATCH", changes=prepared["changes"])
        db.execute("INSERT INTO commands VALUES (?,?,?,?,?,?,?,?)",
                   ("legacy", "old", "PREPARED", str(source), before, after,
                    json.dumps(receipt["changes"]), json.dumps(receipt)))
    assert bridge.apply("legacy")["state"] == "APPLIED" and legacy.read_bytes() == after
    bridge.recover("legacy", str(legacy), sha(after), "undo")
    assert Path(bridge.apply("undo")["output"]).read_bytes() == before


@pytest.mark.parametrize("damage", ["flip", "truncate"])
def test_chaos_5_cas_corruption_blocks_publication(tmp_path, damage):
    bridge = Bridge(tmp_path)
    source = _points(tmp_path / "work/records.wt", 100)
    original = file_sha256(source)
    receipt = bridge.prepare(str(source), original, [1], "corrupt", attributes={"ID": 777})
    digest = receipt["candidate_sha256"]
    path = bridge._store.path_for(digest)
    data = bytearray(path.read_bytes())
    assert sha(data) == digest
    if damage == "flip":
        data[len(data) // 2] ^= 1
    else:
        data.pop()
    path.write_bytes(data)
    with pytest.raises(BridgeError, match="ARTIFACT_OBJECT_CORRUPT"):
        bridge._store.read_bytes(digest)
    with pytest.raises(BridgeError, match="ARTIFACT_OBJECT_CORRUPT"):
        bridge.apply("corrupt")
    assert bridge.status("corrupt")["state"] == "PREPARED"
    assert not Path(receipt["output"]).exists() and file_sha256(source) == original


def test_chaos_6_parallel_single_flight_per_warm_key(tmp_path, monkeypatch):
    exe, dll = tmp_path / "worker.bin", tmp_path / "library.bin"
    exe.write_bytes(b"worker")
    dll.write_bytes(b"library")
    paths = [_points(tmp_path / f"key{i}.wt", 1) for i in range(4)]
    # All constructors must overlap. A serialized implementation breaks this
    # barrier regardless of scheduler speed. Same-key callers must share one PID.
    starts = Barrier(4, timeout=10)
    callers = Barrier(8, timeout=10)
    closed = []

    class Buffer:
        active = 1
        desktop = SimpleNamespace(name="synthetic")

        def __init__(self, executable, library, state, folder):
            assert (executable, library) == (exe, dll)
            assert Path(state["checkpoint"]).is_file()
            self.process = SimpleNamespace(pid=100 + starts.wait(), returncode=None,
                                           poll=lambda: self.process.returncode)
            self.started = time()

        def ask(self, action):
            assert action == "status"
            return dict(revision=0, active=1)

        def close(self):
            closed.append(self.process.pid)
            self.process.returncode = 0

    monkeypatch.setattr(worker_pool, "_NativeBuffer", Buffer)
    monkeypatch.setattr(worker_pool, "_guard_owned_process", lambda proc: nullcontext())
    monkeypatch.setattr(worker_pool, "backend_configuration", lambda root: (exe, dll))
    monkeypatch.setattr(worker_pool._Slot, "rss_mb", lambda slot: 1)
    with worker_pool.NativeWorkerPool(tmp_path, tmp_path / "pool", max_workers=4) as pool:
        def inspect(path):
            callers.wait()
            return pool.inspect_warm(path)

        with ThreadPoolExecutor(8) as executor:
            replies = list(executor.map(inspect, paths * 2))
        assert len(pool.started_processes) == 4 and not pool._in_flight_starts
        assert len({r["pid"] for r in replies}) == 4
        for a, b in zip(replies[:4], replies[4:], strict=True):
            assert a["pid"] == b["pid"] and a["reused_session"] != b["reused_session"]
    assert sorted(closed) == [100, 101, 102, 103]


def test_chaos_6_n02_independent_wp_arc_and_region_counts(tmp_path):
    bridge = Bridge(tmp_path)
    source = _create(bridge, "regions.wp", [box(x, 0, x + 10, 10) for x in (0, 10, 30)], LOCAL)
    assert struct.unpack_from("<I12xI", source.read_bytes(), 260) == (4, 3)
    _delete(bridge, source, [3], "remove")
    candidate = Path(bridge.apply("remove")["output"])
    args = ("feature.delete", {"record_ids": [3]})
    raw, comparison = backend._validate(source, candidate, *args)
    assert struct.unpack_from("<I12xI", raw, 260) == (3, 2)
    assert comparison["removed_ids"] == [3]
    for field, wrong in ((260, 2), (276, 3)):
        data = bytearray(raw)
        struct.pack_into("<I", data, field, wrong)
        bad = tmp_path / f"bad{field}.wp"
        bad.write_bytes(data)
        with pytest.raises(BridgeError, match="NATIVE_RESULT_DIFF"):
            backend._validate(source, bad, *args)


def test_chaos_6_n05_concurrent_conditional_finish_returns_winner(tmp_path):
    bridge = Bridge(tmp_path)
    with bridge.connect() as db:
        db.execute("INSERT INTO commands VALUES (?,?,?,?,?,?,?,?)",
                   ("race", "digest", "RUNNING", "input.wt", b"original", b"", "[]", "{}"))
    ready = Barrier(2, timeout=10)

    def finish(name):
        ready.wait()
        args = dict(after=b"saved", changes=[]) if name == "prepare" else {}
        return backend._finish_request(bridge, "race", "RUNNING", {"id": "race", "winner": name}, **args)

    with ThreadPoolExecutor(2) as executor:
        results = list(executor.map(finish, ["prepare", "fail"]))
    assert results.count(None) == 1
    winner = results.index(None)
    state, name, blob = [("PREPARED", "prepare", b"saved"), ("FAILED", "fail", b"")][winner]
    assert results[1 - winner] == {"id": "race", "state": state, "winner": name}
    with bridge.connect() as db:
        row, = db.execute("SELECT state,receipt,after_blob FROM commands").fetchall()
        assert row["state"] == state and json.loads(row["receipt"])["winner"] == name
        assert row["after_blob"] == blob


def test_chaos_6_clear_fences_pending_snapshot_publication(tmp_path, monkeypatch):
    path = _points(tmp_path / "layer.wt", 3)
    clear_native_cache()
    entered, release = Event(), Event()
    parse = snapshot.AttributeReader

    def paused(*args, **kwargs):
        entered.set()
        assert release.wait(10)
        return parse(*args, **kwargs)

    with ThreadPoolExecutor(1) as executor, monkeypatch.context() as context:
        context.setattr(snapshot, "AttributeReader", paused)
        task = executor.submit(read_snapshot, path)
        try:
            assert entered.wait(10)
            old = CACHE_MANAGER.generation()
            CACHE_MANAGER.clear_all()
            assert CACHE_MANAGER.generation() == old + 1
        finally:
            release.set()
        assert task.result(timeout=10).ids == (1, 2, 3)
    assert snapshot.snapshot_cache_stats()["entries"] == 0
    assert read_snapshot(path).ids == (1, 2, 3)
    assert snapshot.snapshot_cache_stats()["entries"] == 1
    clear_native_cache()
