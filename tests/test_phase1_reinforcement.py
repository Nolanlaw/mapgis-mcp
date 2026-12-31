"""Phase 1 regression tests on saved MapGIS vectors and real project ledgers."""

import asyncio
from collections import Counter
from hashlib import sha256
import json
from math import fsum, sqrt
import os
from pathlib import Path
import shutil

from pyproj import CRS
import pytest
import shapely
from shapely.geometry import LineString, Point, Polygon, box, mapping
from shapely.ops import unary_union

from mapgis_agent.attribute_codec import Reader as AttributeReader
from mapgis_agent.core import Bridge, BridgeError, read_native
from mapgis_agent.creation import prepare_creation, prepare_modern_crs_creation
from mapgis_agent.crs_contract import read_crs_sidecar, sidecar_path
from mapgis_agent.drc import check_frames, run_drc_audit
from mapgis_agent.features import read_features
from mapgis_agent.map_plan import MapPlanEngine
from mapgis_agent.mcp_surface import _Operations
from mapgis_agent.object_store import ContentAddressedStore, ObjectStoreError
from mapgis_agent.server import build_server
from mapgis_agent.vector import prepare_vector_operation


LOCAL = {
    "kind": "local", "name": "Phase 1 synthetic grid", "axis_order": "xy",
    "unit": "metre", "reference_sha256": "0" * 64,
}


def _digest(path):
    return sha256(path.read_bytes()).hexdigest()


def _features(geometries, properties=None):
    if properties is None:
        properties = [{"ID": i + 1} for i in range(len(geometries))]
    return {"type": "FeatureCollection", "features": [
        {"type": "Feature", "id": str(i), "properties": row,
         "geometry": geom if isinstance(geom, dict) else mapping(geom)}
        for i, (geom, row) in enumerate(zip(geometries, properties, strict=True), 1)
    ]}


def _publish(bridge, prepared):
    assert prepared["state"] == "PREPARED"
    applied = bridge.apply(prepared["id"])
    assert applied["state"] == "APPLIED"
    path = Path(applied["output"])
    assert _digest(path) == prepared["candidate_sha256"]
    return path


def _local_layer(bridge, name, geometries, properties=None):
    template = {"name": name, "map_scale": 1000, "crs": LOCAL}
    prepared = prepare_creation(bridge, _features(geometries, properties), template, "seed")
    return _publish(bridge, prepared)


def _modern_point(bridge, epsg=4528, x=40_500_100):
    template = {"name": "sample.wt", "map_scale": 1000,
                "crs": {"definition": f"EPSG:{epsg}", "axis_order": "xy"}}
    features = _features([Point(x, 2_800_000)], [{"ID": 17, "code": "SAMPLE_A"}])
    return _publish(bridge, prepare_modern_crs_creation(bridge, features, template, "modern"))


def _assert_4528(path):
    assert sidecar_path(path).is_file()
    contract, crs = read_crs_sidecar(path)
    digest = _digest(path)
    assert crs.to_epsg() == 4528
    assert contract["file_name"] == path.name
    assert contract["file_sha256"] == digest
    source = read_features(str(path), digest)["source"]
    assert source["crs_wkt"]
    assert CRS.from_wkt(source["crs_wkt"]).to_epsg() == 4528
    assert source["crs_sidecar"] == contract
    return contract


def _vector(bridge, operation, source, parameters, name="result.wl", crs=LOCAL):
    template = {"name": name, "map_scale": 1000, "crs": crs}
    prepared = prepare_vector_operation(bridge, operation, source, template, parameters, "derive")
    _, reader, _ = read_native(_publish(bridge, prepared))
    return reader, prepared["qa"]


def _edges(reader):
    # Compare multisets so neither record order nor line orientation matters.
    return Counter(
        (rid, code, *sorted(line.coords))
        for rid, code, line in zip(reader.data["ID"], reader.data["code"], reader.geom, strict=True)
    )


# Cluster 1 — vector operations and feature readback


@pytest.mark.parametrize("x0,y0", [(0, 0), (40_500_000, 2_800_000)], ids=["local", "cgcs2000-zone40"])
def test_node_non_binary_intersection_conserves_all_segments_and_length(tmp_path, x0, y0):
    a0, a1 = (x0, y0), (x0 + 1, y0 + 1)
    b0, b1 = (x0, y0 + 1), (x0 + 1, y0 - 1)
    cross = (x0 + 1 / 3, y0 + 1 / 3)
    lines = [LineString([a0, a1]), LineString([b0, b1])]
    source = _features(lines, [{"ID": 17, "code": "A"}, {"ID": 42, "code": "B"}])
    crs = ({"definition": "EPSG:4528", "axis_order": "xy", "crs_delivery_mode": "dual_sidecar"}
           if x0 else LOCAL)
    reader, qa = _vector(Bridge(tmp_path), "topology.node", source, {}, crs=crs)

    assert len(reader.geom) == qa["output_count"] == 4
    assert _edges(reader) == Counter([
        (17, "A", a0, cross), (17, "A", cross, a1),
        (42, "B", b0, cross), (42, "B", cross, b1),
    ])
    for code, original in zip(("A", "B"), lines, strict=True):
        lengths = [g.length for key, g in zip(reader.data["code"], reader.geom, strict=True) if key == code]
        assert fsum(lengths) == pytest.approx(original.length, rel=0, abs=1e-14)
    assert fsum(g.length for g in reader.geom) == pytest.approx(sqrt(2) + sqrt(5), rel=0, abs=1e-14)


def test_node_overlapping_lines_preserve_multi_source_provenance(tmp_path):
    a, b, c, d = (0, 0), (5, 0), (10, 0), (15, 0)
    source = _features([LineString([a, c]), LineString([b, d])],
                       [{"ID": 17, "code": "A"}, {"ID": 42, "code": "B"}])
    reader, _ = _vector(Bridge(tmp_path), "topology.node", source, {})
    assert len(reader.geom) == 4
    assert _edges(reader) == Counter([
        (17, "A", a, b), (17, "A", b, c), (42, "B", b, c), (42, "B", c, d),
    ])
    assert fsum(g.length for g in reader.geom) == 20


def test_trim_dangles_non_binary_intersection_preserves_retained_lines(tmp_path):
    # Both diagonals extend 1/24 in x past the apex. The open fault is also
    # shorter than the trimming threshold and must survive on role alone.
    a, b, apex = (0, 0), (0, 1), (1 / 3, 1 / 3)
    fault = LineString([(2, 0), (2, 1 / 16)])
    lines = [LineString([a, (3 / 8, 3 / 8)]), LineString([b, (3 / 8, 1 / 4)]),
             LineString([a, b]), fault]
    rows = [{"ID": i, "code": code, "role": "boundary" if code != "F" else "fault"}
            for i, code in enumerate("ABCF", 1)]
    reader, qa = _vector(Bridge(tmp_path), "topology.trim_dangles",
                         _features(lines, rows), {"max_length": 0.1})
    assert qa["trimmed_branches"] == 2
    assert qa["trimmed_length"] == pytest.approx((sqrt(2) + sqrt(5)) / 24, rel=0, abs=1e-14)
    assert qa["preserved_nonboundary_ids"] == ["4"]
    assert _edges(reader) == Counter([
        (1, "A", a, apex), (2, "B", b, apex), (3, "C", a, b), (4, "F", *fault.coords),
    ])
    assert dict(zip(reader.data["code"], reader.data["role"], strict=True)) == {
        "A": "boundary", "B": "boundary", "C": "boundary", "F": "fault",
    }
    kept = dict(zip(reader.data["code"], reader.geom, strict=True))
    assert kept["F"].equals_exact(fault, 0)
    for code, original, overrun in [("A", lines[0], sqrt(2) / 24), ("B", lines[1], sqrt(5) / 24)]:
        assert kept[code].length + overrun == pytest.approx(original.length, rel=0, abs=1e-14)
    ring = shapely.line_merge(unary_union([kept[k] for k in "ABC"]))
    assert ring.is_ring and Polygon(ring).area == pytest.approx(1 / 6, rel=0, abs=1e-14)


def test_simplify_shared_edge_polygons_preserves_coverage_zero_gap_zero_overlap(tmp_path):
    edge = [(5, 0), (5, 1), (5.25, 2), (4.25, 3), (4.25, 4), (5.25, 5), (5, 6), (5, 7)]
    polygons = [Polygon([(0, 0), *edge, (0, 7)]), Polygon([(10, 7), *reversed(edge), (10, 0)])]
    extent = box(0, 0, 10, 7)
    assert shapely.coverage_is_valid(polygons)
    # Opposite traversals resolve the same distance tie differently when
    # simplified independently. Both errors cancel in a sum-of-areas check.
    left, right = [g.simplify(0.5, preserve_topology=True) for g in polygons]
    assert left.intersection(right).area == 0.375
    assert extent.difference(left.union(right)).area == 0.375

    reader, qa = _vector(Bridge(tmp_path), "geometry.simplify", _features(polygons),
                         {"tolerance": 0.5}, name="reduced.wp")
    assert qa["coverage_preserved"] is True
    assert qa["algorithm"] == "geos_coverage_simplify"
    assert len(reader.geom) == 2
    assert shapely.coverage_is_valid(reader.geom)
    assert shapely.count_coordinates(reader.geom) < shapely.count_coordinates(polygons)
    first, second = reader.geom
    assert first.intersection(second).area == 0.0
    merged = unary_union(reader.geom)
    assert merged.geom_type == "Polygon" and not merged.interiors
    assert merged.equals(extent)
    assert merged.area == first.area + second.area == 70


def test_read_features_returns_effective_crs_from_sidecar(tmp_path):
    _assert_4528(_modern_point(Bridge(tmp_path)))


@pytest.mark.parametrize("geometry", [
    Point(120, 30, 675),
    {"type": "Point", "coordinates": [120, 30, 675, 1.0]},
], ids=["xyz", "xyzm"])
def test_projection_transform_rejects_3d_z_and_m_coordinates(tmp_path, geometry):
    template = {"name": "projected.wt", "map_scale": 1000,
                "crs": {"definition": "EPSG:3857", "axis_order": "xy"}}
    params = {"source_crs": {"definition": "EPSG:4326", "axis_order": "xy"}}
    with pytest.raises(BridgeError, match="NATIVE_2D_REQUIRED"):
        prepare_vector_operation(Bridge(tmp_path), "projection.transform", _features([geometry]),
                                 template, params, "project")


# Cluster 2 — saved-layer DRC, coordinate frames and WP topology


@pytest.mark.parametrize("segments,rule,record_ids", [
    pytest.param([
        [(0, 0), (10, 0)], [(10, 0), (10, 10)], [(10, 10), (0, 10)], [(0, 10), (0, 0)],
        [(0, 0), (10, 10)], [(0, 10), (10, 0)],
    ], "DRC_LINE_CROSSING", [5, 6], id="diagonals-in-closed-frame"),
    pytest.param([[(0, 0), (10, 0)], [(5, 0), (5, 10)]],
                 "DRC_UNNODED_JUNCTION", [1, 2], id="T-junction"),
    pytest.param([[(0, 0), (10, 0)], [(2, 0), (8, 0)]],
                 "DRC_LINE_OVERLAP", [1, 2], id="overlap"),
])
def test_drc_detects_unnoded_crossing_diagonals_and_t_junction_and_overlap(
    tmp_path, segments, rule, record_ids,
):
    lines = [LineString(segment) for segment in segments]
    # Attribute IDs deliberately repeat. Findings must point to physical slots.
    path = _local_layer(Bridge(tmp_path), "lines.wl", lines, [{"ID": 77} for _ in lines])
    report = run_drc_audit([path])
    assert report["summary"]["passed"] is False
    errors = [row for row in report["violations"] if row["severity"] == "ERROR"]
    assert [(row["rule_id"], row["record_ids"]) for row in errors] == [(rule, record_ids)]
    first, second = (lines[i - 1] for i in record_ids)
    assert first.intersection(second).covers(Point(errors[0]["coords"]))


def test_drc_preserves_intentional_open_fault_endpoints(tmp_path):
    path = _local_layer(Bridge(tmp_path), "fault.wl", [LineString([(0, 0), (3, 4)])],
                        [{"ID": 1, "role": "fault"}])
    report = run_drc_audit([path])
    assert report["files"][0]["topology"]["features"] == 1
    assert report["summary"]["passed"] is True
    assert not any(row["rule_id"] == "DRC_DANGLE" for row in report["violations"])


# CGCS2000 6-degree zones 13–23 and 3-degree zones 25–45, including both ends.
ZONED_CRS = [(4491 + i, 13 + i) for i in range(11)] + [(4513 + i, 25 + i) for i in range(21)]


@pytest.mark.parametrize("epsg,x,valid", [
    *((epsg, 500_000, False) for epsg, _ in ZONED_CRS),
    *((epsg, zone * 1_000_000 + 510_000, True) for epsg, zone in ZONED_CRS),
    (4527, 40_500_000, False),
    (4549, 39_500_000, False),
    (4549, 25_500_000, False),
    (4549, 13_500_000, False),
    (4549, 500_100, True),
])
def test_drc_all_china_gauss_kruger_zones_false_easting(tmp_path, epsg, x, valid):
    path = _modern_point(Bridge(tmp_path), epsg, x)
    if not valid:
        with pytest.raises(BridgeError, match="AUDIT_FALSE_EASTING"):
            run_drc_audit([path], reference_crs=f"EPSG:{epsg}", enforce_frames=True)
        return

    report = run_drc_audit([path], reference_crs=f"EPSG:{epsg}", enforce_frames=True)
    assert report["summary"]["passed"] is True
    frame = report["files"][0]["crs"]
    assert frame["epsg"] == epsg
    assert frame["false_easting"] == (x // 1_000_000) * 1_000_000 + 500_000


@pytest.mark.parametrize("left,right,error", [
    (4527, 4548, "AUDIT_FALSE_EASTING"),
    (4491, 4502, "AUDIT_FALSE_EASTING"),
    (4527, 4528, "AUDIT_CRS_MISMATCH"),
])
def test_drc_check_frames_distinguishes_false_easting_from_meridian_change(left, right, error):
    a, b = CRS.from_epsg(left), CRS.from_epsg(right)
    for pair in [(a, b), (b, a)]:
        with pytest.raises(BridgeError, match=error):
            check_frames(*pair)


def _cold_path(bridge, source):
    # Publication may already have parsed the staged file. A fresh path avoids
    # relying on the internals or lifetime of a process-wide cache.
    target = bridge.root / "work" / source.name
    shutil.copyfile(source, target)
    if sidecar_path(source).exists():
        shutil.copyfile(sidecar_path(source), sidecar_path(target))
    return target


def _observe_parses(monkeypatch):
    calls = []
    original = AttributeReader.__init__

    def counted(self, filepath, *args, **kwargs):
        calls.append(Path(filepath))
        original(self, filepath, *args, **kwargs)

    monkeypatch.setattr(AttributeReader, "__init__", counted)
    return calls


def test_wp_drc_audit_parses_reader_only_once(tmp_path, monkeypatch):
    bridge = Bridge(tmp_path)
    wp = _local_layer(bridge, "adjacent.wp", [box(0, 0, 5, 5), box(5, 0, 10, 5)])
    path = _cold_path(bridge, wp)
    calls = _observe_parses(monkeypatch)
    report = run_drc_audit([path])
    assert calls == [path]
    assert report["summary"]["passed"] is True
    assert report["files"][0]["topology"] == {"features": 2, "invalid": 0, "empty": 0}
    assert not any(row["rule_id"] in {"DRC_WP_ARC_TOPOLOGY", "DRC_EULER_ANOMALY"}
                   for row in report["violations"])


# Cluster 3 — copy, MapPlan publication, cache isolation and object integrity


def test_bridge_copy_preserves_crs_sidecar_and_detects_tampering(tmp_path):
    bridge = Bridge(tmp_path)
    path = _modern_point(bridge)
    original = sidecar_path(path).read_bytes()
    receipt = bridge.copy(str(path), "copy-crs")
    copied = Path(receipt["path"])
    assert copied != path and copied.name == path.name
    assert copied.read_bytes() == path.read_bytes()
    metadata = sidecar_path(copied)
    assert metadata.read_bytes() == original
    _assert_4528(copied)
    assert bridge.copy(str(path), "copy-crs") == receipt

    # Whitespace leaves the contract valid but changes the bytes sealed at copy time.
    metadata.write_bytes(original + b"\n")
    assert read_crs_sidecar(copied)[1].to_epsg() == 4528
    with pytest.raises(BridgeError):
        bridge.copy(str(path), "copy-crs")
    assert metadata.read_bytes() == original + b"\n"
    assert sidecar_path(path).read_bytes() == original


def _plan_input(path):
    return {"role": "file", "source_file": str(path), "expected_sha256": _digest(path)}


def _report(node):
    path = Path(node["paths"]["report"])
    assert _digest(path) == node["outputs"]["report"]["sha256"]
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.mark.parametrize("new_name", [None, "renamed.wt"], ids=["keep-name", "rename"])
def test_map_plan_preserves_crs_sidecar_through_work_copy_and_drc(tmp_path, new_name):
    path = _modern_point(Bridge(tmp_path))
    original = _assert_4528(path)
    spec = {
        "plan_id": "plan-crs", "crs": "EPSG:4528", "unit": "metre", "scale": 1000,
        "nodes": [
            {"id": "copy", "op": "work.copy", "inputs": [_plan_input(path)],
             "params": {"name": new_name} if new_name else {}},
            {"id": "audit", "op": "drc.audit", "params": {"enforce_frames": True},
             "inputs": [{"role": "layer", "from_node": "copy", "output_key": "file"}]},
        ],
    }
    result = MapPlanEngine(tmp_path).apply(spec, expected_epoch=0)
    assert result["status"] == "COMPLETE"
    assert result["executed_nodes"] == ["copy", "audit"]
    copy = result["completed"]["copy"]
    copied = Path(copy["paths"]["file"])
    assert copied != path and copied.name == (new_name or path.name)
    assert _digest(copied) == copy["outputs"]["file"]["sha256"] == original["file_sha256"]
    assert _assert_4528(copied) == original | {"file_name": copied.name}
    assert copy["outputs"]["file"]["sidecar"]["sha256"] == _digest(sidecar_path(copied))

    audit = _report(result["completed"]["audit"])
    assert audit["summary"]["passed"] is True
    [layer] = audit["files"]
    audited = Path(layer["file"])
    assert audited != path and audited.name == copied.name
    assert layer["sha256"] == original["file_sha256"]
    assert layer["crs"]["epsg"] == 4528
    assert layer["crs"]["false_easting"] == 40_500_000
    assert _assert_4528(audited) == original | {"file_name": copied.name}
    assert read_crs_sidecar(path)[0] == original


def test_map_plan_generic_node_commits_id_only_prepared_result(tmp_path, monkeypatch):
    bridge = Bridge(tmp_path)
    lines = [LineString([(0, 0), (3, 4)]), LineString([(4, 5), (6, 7)])]
    path = _local_layer(bridge, "units.wl", lines, [{"ID": 7, "code": "SEED"}, {"ID": 7, "code": "KEEP"}])
    before = path.read_bytes()
    # The tool name forces generic dispatch. The built-in file.patch node
    # performs its own commit and would bypass _Operations.run_plan_node.
    spec = {
        "plan_id": "plan-patch", "crs": "LOCAL", "unit": "metre", "scale": 1000,
        "nodes": [{"id": "patch", "op": "mapgis_prepare_patch", "inputs": [_plan_input(path)],
                   "params": {"record_ids": [1], "attributes": {"code": "DONE"}}}],
    }
    server = build_server(tmp_path, "compact")
    preparations = []
    run = _Operations.run

    def observe(tool, arguments):
        receipt = run(tool, arguments)
        if tool.name == "mapgis_prepare_patch":
            preparations.append(receipt.copy())
        return receipt

    monkeypatch.setattr(_Operations, "run", staticmethod(observe))
    result = asyncio.run(server.call_tool("mapgis_run_plan", {
        "action": "apply", "arguments": {"spec": spec, "expected_epoch": 0},
    }))
    assert isinstance(result, dict), result
    [prepared] = preparations
    assert prepared["state"] == "PREPARED" and "request_id" not in prepared
    assert prepared["id"]
    assert result["status"] == "COMPLETE"
    node = result["completed"]["patch"]
    report = _report(node)
    ledger = bridge.status(prepared["id"])
    assert ledger["id"] == report["id"] == prepared["id"]
    assert ledger["state"] == report["state"] == "APPLIED"
    assert ledger["output_exists"] and ledger["output_matches"]
    published = Path(ledger["output"])
    output = Path(node["paths"]["file"])
    assert output != path and output.is_file()
    assert published == Path(report["output"]) == Path(prepared["output"])
    assert _digest(output) == node["outputs"]["file"]["sha256"] == prepared["candidate_sha256"]
    assert output.read_bytes() == published.read_bytes() != before
    _, reader, _ = read_native(output)
    assert reader.data["code"].tolist() == ["DONE", "KEEP"]
    assert reader.data["ID"].tolist() == [7, 7]
    assert list(reader.geom) == lines
    assert path.read_bytes() == Path(prepared["source"]).read_bytes() == before


def _rewrite_same_size_and_time(path, data):
    old = path.stat()
    assert len(data) == old.st_size and data != path.read_bytes()
    path.write_bytes(data)
    os.utime(path, ns=(old.st_atime_ns, old.st_mtime_ns))
    assert path.stat().st_mtime_ns == old.st_mtime_ns


@pytest.mark.parametrize("change", ["vector", "sidecar", "delete-sidecar"])
def test_read_native_cache_isolation_and_tamper_invalidation(tmp_path, monkeypatch, change):
    bridge = Bridge(tmp_path)
    path = _cold_path(bridge, _modern_point(bridge))
    metadata = sidecar_path(path)
    contract = read_crs_sidecar(path)[0]
    calls = _observe_parses(monkeypatch)
    blob, reader, sections = read_native(path)
    assert calls == [path]
    assert blob == path.read_bytes()
    assert reader.effective_crs.to_epsg() == 4528
    original_data = reader.data.copy(deep=True)
    original_geom = list(reader.geom)
    original_bbox = tuple(reader.bbox)
    original_sections = sections.copy()

    reader.data.loc[:, "code"] = "POISONED"
    reader.geom[0] = Point(-1, -2)
    reader.bbox[0] = -123
    reader.mapgis_crs_contract["ellipsoid"]["semi_major_m"] = 1
    sections.clear()

    second_blob, second, second_sections = read_native(path)
    assert calls == [path]
    assert second_blob == blob
    assert second.data.equals(original_data)
    assert list(second.geom) == original_geom
    assert tuple(second.bbox) == original_bbox
    assert second.mapgis_crs_contract == contract
    assert second_sections == original_sections

    assert blob.count(b"SAMPLE_A") == 1
    edited = blob.replace(b"SAMPLE_A", b"SAMPLE_B")
    if change == "vector":
        _rewrite_same_size_and_time(path, edited)
        with pytest.raises(BridgeError, match="CRS_SIDECAR_STALE"):
            read_native(path)
    elif change == "sidecar":
        _rewrite_same_size_and_time(metadata, b"!" + metadata.read_bytes()[1:])
        with pytest.raises(BridgeError, match="CRS_SIDECAR_INVALID"):
            read_native(path)
    else:
        metadata.unlink()
        current, plain, _ = read_native(path)
        assert current == blob
        assert not getattr(plain, "effective_crs", plain.crs)
        assert not hasattr(plain, "mapgis_crs_contract")
        # Without the sidecar, the same byte edit is a valid native attribute update.
        _rewrite_same_size_and_time(path, edited)
        current, changed, _ = read_native(path)
        assert current == edited
        assert changed.data["code"].tolist() == ["SAMPLE_B"]


def test_object_store_put_short_circuits_existing_and_detects_corruption(tmp_path, monkeypatch):
    source = tmp_path / "candidate.bin"
    payload = b"phase-one-original"
    source.write_bytes(payload)
    digest = _digest(source)
    store = ContentAddressedStore(tmp_path / "objects")
    obj = store.put(source, expected_digest=digest)
    assert (obj.digest, obj.size) == (digest, len(payload))
    target = store.path_for(digest)
    assert target.read_bytes() == payload
    # A fixed past timestamp makes rewrites observable on coarse clocks too.
    os.utime(target, (1_600_000_000, 1_600_000_000))
    stamp = target.stat().st_mtime_ns

    def unexpected_staging(*args, **kwargs):
        pytest.fail("put staged an already sealed object with a known digest")

    with monkeypatch.context() as patch:
        patch.setattr("mapgis_agent.object_store._staged_copy", unexpected_staging)
        assert store.put(source, expected_digest=digest) == obj
    assert target.stat().st_mtime_ns == stamp
    assert target.read_bytes() == payload

    changed = payload[:-1] + b"!"
    _rewrite_same_size_and_time(source, changed)
    with pytest.raises(ObjectStoreError, match="ARTIFACT_CANDIDATE_CHANGED"):
        store.put(source, expected_digest=digest)
    assert target.read_bytes() == payload

    source.write_bytes(payload)
    _rewrite_same_size_and_time(target, changed)
    with pytest.raises(ObjectStoreError, match="ARTIFACT_OBJECT_CORRUPT"):
        store.put(source, expected_digest=digest)
    assert target.read_bytes() == changed
    assert source.read_bytes() == payload
