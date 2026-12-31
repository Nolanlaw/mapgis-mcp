"""Phase 2 regression tests on temporary native files, ledgers and interchange packages."""
from __future__ import annotations

import asyncio
from collections import Counter
from contextlib import closing, nullcontext
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
import struct
import threading
from types import MappingProxyType, SimpleNamespace
from unittest.mock import patch
import xml.etree.ElementTree as ET

import pyogrio
from pyproj import CRS, Transformer
import pytest
from shapely.geometry import LineString, Point, Polygon, box, mapping

from mapgis_agent import (
    comparison, creation, dbs_multisheet as dbs, drc, exchange, interchange,
    map_plan, native_backend as backend, response_codec as codec, snapshot, topology, worker_pool,
)
from mapgis_agent.core import Bridge, BridgeError, clear_native_cache, read_native
from mapgis_agent.crs_contract import sidecar_path
from mapgis_agent.deletion import prepare_deletion
from mapgis_agent.features import read_features
from mapgis_agent.jobs import JobManager
from mapgis_agent.map_plan import MapPlanEngine
from mapgis_agent.map_sheets import map_sheets
from mapgis_agent.server import build_server
from mapgis_agent.snapshot import read_snapshot, snapshot_cache_stats
from mapgis_agent.spatial_index import TwoLevelSpatialIndex, get_layer_strtree


LOCAL = {"kind": "local", "name": "test drawing", "axis_order": "xy", "unit": "unknown",
         "reference_sha256": "a" * 64}
MODERN = {"definition": "EPSG:4528", "axis_order": "xy", "crs_delivery_mode": "dual_sidecar"}
X, Y = 40_500_001.25, 2_880_000.0


@pytest.fixture(autouse=True)
def isolated_caches():
    clear_native_cache()
    try:
        yield
    finally:
        clear_native_cache()


@pytest.fixture
def bridge(tmp_path):
    return Bridge(tmp_path)


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def binding(path):
    return {"file": str(path), "expected_sha256": digest(path)}


def prepare(bridge, name, geometries, *, props=None, texts=None, styles=None, modern=False):
    """Exercise the creator and the command ledger for every native input."""
    request = name.replace(".", "-")
    features = []
    for i, geom in enumerate(geometries):
        row = {"type": "Feature", "id": f"feature-{i + 1}", "geometry": mapping(geom),
               "properties": props[i] if props is not None else {"ID": i + 1}}
        if texts is not None and texts[i] is not None:
            row["text"] = texts[i]
        if styles is not None:
            row["style"] = styles[i]
        features.append(row)
    result = creation.prepare_creation(
        bridge, {"type": "FeatureCollection", "features": features},
        {"name": name, "map_scale": 50000, "crs": MODERN if modern else LOCAL}, request)
    assert result["state"] == "PREPARED" and not Path(result["output"]).exists()
    return request


def publish(bridge, name, geometries, **options):
    result = bridge.apply(prepare(bridge, name, geometries, **options))
    path = Path(result["output"])
    assert result["state"] == "APPLIED" and path.is_file()
    return path


def replace_same_stat(path, new):
    old = path.stat()
    assert old.st_size == len(new) and path.read_bytes() != new
    path.write_bytes(new)
    os.utime(path, ns=(old.st_atime_ns, old.st_mtime_ns))
    assert (path.stat().st_size, path.stat().st_mtime_ns) == (old.st_size, old.st_mtime_ns)


def test_immutable_snapshot_with_deleted_slots_and_lazy_spatial_frame(bridge, monkeypatch):
    source = publish(bridge, "slots.wt", [Point(i, i * 2) for i in range(5)],
                     props=[{"ID": 99, "岩性": v} for v in "甲乙丙丁戊"],
                     texts=list("子丑寅卯辰"))
    prepare_deletion(bridge, str(source), digest(source), [1, 3], "holes")
    path = Path(bridge.apply("holes")["output"])
    clear_native_cache()
    builds = []
    construct = snapshot.AttributeReader._build_geodataframe

    def track_build(reader):
        builds.append(reader)
        return construct(reader)

    monkeypatch.setattr(snapshot.AttributeReader, "_build_geodataframe", track_build)
    snap = read_snapshot(path)
    assert isinstance(snap, snapshot.ImmutableNativeSnapshot)
    assert snap.ids == (2, 4, 5)
    assert isinstance(snap.id_to_row, MappingProxyType) and snap.id_to_row == {2: 0, 4: 1, 5: 2}
    assert snap.geom_array.flags.writeable is False
    with pytest.raises(ValueError):
        snap.geom_array[0] = Point(100, 200)
    with pytest.raises(TypeError):
        snap.id_to_row[3] = 1
    with pytest.raises(TypeError):
        snap.all_annotation_texts()[2] = "改"
    assert snap.annotation_text(3) is None and snap.annotation_text(4) == "卯"
    with pytest.raises(BridgeError, match="RECORD_IDS"):
        read_features(**binding(path), record_ids=[3])

    attrs = snap.batch_attributes([1, 0])
    styles = snap.batch_styles([1, 0])
    assert attrs[0] == {"ID": 99, "岩性": "丁"} and styles[0]["point_type"] == 0
    attrs[0]["岩性"] = "改"
    styles[0]["point_type"] = 3
    attrs.clear()
    styles.reverse()
    clone = snap.clone_reader()
    clone.geom.clear()
    clone.data.iloc[1, 0] = 7
    clone.point_params.loc[:, "point_type"] = 2
    rows = bridge.inspect(str(path))["rows"]
    rows[1]["attributes"].clear()
    rows[1]["style"].clear()
    view = read_features(**binding(path), record_ids=[5, 4])["collection"]["features"]
    assert [(row["id"], row["text"]) for row in view] == [("4", "卯"), ("5", "辰")]
    assert builds == [] and "geodataframe" not in vars(snap._reader)
    fresh = read_snapshot(path)
    assert fresh is snap and fresh.row_attributes(1) == {"ID": 99, "岩性": "丁"}
    assert fresh.row_style(1)["point_type"] == 0 and fresh.geometries[1] == Point(3, 6)
    frame = fresh.geodataframe
    assert "geodataframe" in vars(snap._reader)
    assert list(frame.geometry) == [Point(1, 2), Point(3, 6), Point(4, 8)]
    frame.geometry.array[0] = Point(-1, -1)
    assert frame.geometry.iloc[0] == Point(-1, -1)
    assert list(fresh.geodataframe.geometry) == [Point(1, 2), Point(3, 6), Point(4, 8)]
    assert builds == [snap._reader]


@pytest.mark.parametrize("target", ["vector", "sidecar"])
def test_snapshot_binds_both_hashes_even_with_identical_stat(bridge, target):
    path = publish(bridge, "bound.wt", [Point(X, Y)], modern=True)
    side = sidecar_path(path)
    snap = read_snapshot(path)
    assert (snap.blob_sha256, snap.sidecar_sha256) == (digest(path), digest(side))
    contract = snap.crs_contract
    contract["native_header_representation"].clear()
    assert read_snapshot(path).crs_contract == json.loads(side.read_bytes())
    misses = snapshot_cache_stats()["misses"]
    if target == "vector":
        raw = bytearray(path.read_bytes())
        raw[-1] ^= 1
        replace_same_stat(path, raw)
    else:
        replace_same_stat(side, side.read_bytes().replace(digest(path).encode(), b"0" * 64))
    with pytest.raises(BridgeError, match="CRS_SIDECAR_STALE"):
        read_snapshot(path)
    assert snapshot_cache_stats()["misses"] == misses + 1


@pytest.mark.parametrize("budget", ["bytes", "entries"])
def test_snapshot_lru_touches_and_counts_evictions(bridge, budget):
    paths = [publish(bridge, f"p{i}.wt", [Point(i, 0)]) for i in range(3)]
    size = read_snapshot(paths[0]).estimated_bytes
    assert all(read_snapshot(p).estimated_bytes == size for p in paths)
    max_bytes, max_entries = (2 * size, 8) if budget == "bytes" else (8 * size, 2)
    clear_native_cache()
    try:
        snapshot.configure_snapshot_cache(max_bytes=max_bytes, max_entries=max_entries)
        first, second = map(read_snapshot, paths[:2])
        assert read_snapshot(paths[0]) is first
        read_snapshot(paths[2])
        assert snapshot_cache_stats() == dict(hits=1, misses=3, evictions=1, warm_inserts=0,
                                              entries=2, bytes=2 * size, max_bytes=max_bytes,
                                              max_entries=max_entries)
        assert read_snapshot(paths[0]) is first
        assert read_snapshot(paths[1]) is not second
        assert snapshot_cache_stats()["evictions"] == 2
        snapshot.configure_snapshot_cache(max_bytes=size - 1, max_entries=2)
        assert snapshot_cache_stats()["entries"] == snapshot_cache_stats()["bytes"] == 0
        assert read_snapshot(paths[1]) is not read_snapshot(paths[1])
    finally:
        snapshot.configure_snapshot_cache()
        clear_native_cache()


def test_apply_seeds_verified_reader_and_external_rewrite_forces_reparse(bridge):
    replacement = publish(bridge, "other.wt", [Point(9, 5)])
    request = prepare(bridge, "warm.wt", [Point(1, 2)])
    clear_native_cache()
    init = snapshot.AttributeReader.__init__
    with patch.object(snapshot.AttributeReader, "__init__", autospec=True, side_effect=init) as spy:
        path = Path(bridge.apply(request)["output"])
        assert spy.call_count == 1 and snapshot_cache_stats()["warm_inserts"] == 1
        spy.reset_mock()
        snap = read_snapshot(path)
        assert snap.geometries == (Point(1, 2),) and snap.blob_sha256 == digest(path)
        assert snapshot_cache_stats()["hits"] == 1
        spy.assert_not_called()
        replace_same_stat(path, replacement.read_bytes())
        changed = read_snapshot(path)
        spy.assert_called_once()
        assert changed is not snap and changed.geometries == (Point(9, 5),)
        with pytest.raises(BridgeError, match="STALE_SOURCE"):
            read_snapshot(path, expected_sha256=snap.blob_sha256)


@pytest.mark.parametrize("kind", ["wt", "wl", "wp"])
def test_creation_one_final_assembly_then_independent_readback(bridge, kind, monkeypatch):
    options = {}
    if kind == "wt":
        geoms = [Point(X + i * 30, Y) for i in range(3)]
        options = dict(texts=["第四系", None, None], styles=[
            {"point_type": 0}, {"point_type": 2, "radius_mm": 7.5, "filled": 1},
            {"point_type": 3, "radius_mm": 10, "start_angle": 30, "end_angle": 150}])
    elif kind == "wl":
        geoms = [LineString([(X, Y), (X + 3, Y + 2), (X + 10, Y)])]
        options = dict(styles=[{"linetype": 1, "color": 5}])
    else:
        geoms = [Polygon(box(X, Y, X + 10, Y + 10).exterior,
                         [box(X + 2, Y + 2, X + 4, Y + 4).exterior]),
                 box(X + 10, Y, X + 20, Y + 10)]
    events = []
    write, read = Path.write_bytes, creation.read_native

    def track_write(path, data):
        if path.parent.name.startswith("encode-"):
            events.append(("write", sha256(data).hexdigest()))
        return write(path, data)

    def track_read(path):
        if path.parent.name.startswith("encode-"):
            events.append(("read", digest(path)))
        return read(path)

    monkeypatch.setattr(Path, "write_bytes", track_write)
    monkeypatch.setattr(creation, "read_native", track_read)
    path = publish(bridge, "create." + kind, geoms, modern=True, **options)
    assert events == [("write", digest(path)), ("read", digest(path))]
    clear_native_cache()
    snap = read_snapshot(path)
    assert snap.effective_crs.to_epsg() == 4528 and not snap.crs
    assert snap.crs_contract["file_sha256"] == digest(path)
    assert snap.crs_contract["false_easting_m"] == 40_500_000
    assert all(a.equals(b) for a, b in zip(geoms, snap.geometries, strict=True))
    if kind == "wt":
        assert snap.all_annotation_texts() == {1: "第四系", 2: None, 3: None}
        for i, style in enumerate(options["styles"]):
            assert style.items() <= snap.row_style(i).items()
    elif kind == "wl":
        assert snap.row_style(0)["color"] == 5
    else:
        graph = topology.build_wp_dependency_graph(*read_native(path))
        assert graph.shared_arcs == 1 and graph.region_walk_summary == {1: 2, 2: 1}
        region = snap.geometries[0]
        assert sum(len(part.interiors) for part in getattr(region, "geoms", [region])) == 1
        assert region.area == 96


def test_creation_rejects_corrupt_encoding_before_publication(bridge, monkeypatch):
    original = creation.read_native

    def corrupt(path):
        raw = bytearray(path.read_bytes())
        sections = creation._section_entries(raw)
        struct.pack_into("<2d", raw, sections[0][0] + 93 + 7, 50., 50.)
        path.write_bytes(raw)
        return original(path)

    monkeypatch.setattr(creation, "read_native", corrupt)
    with pytest.raises(BridgeError, match="NATIVE_READBACK_GEOMETRY_MISMATCH"):
        prepare(bridge, "bad.wt", [Point(1, 1)])
    assert not list((bridge.root / "deliverables").rglob("bad.wt"))


def test_compare_preparsed_inputs_without_reopening_and_identical_shortcut(bridge):
    before = publish(bridge, "before.wt", [Point(0, 0), Point(1, 1)], texts=["甲", "乙"])
    after = publish(bridge, "after.wt", [Point(0, 0), Point(2, 1)], texts=["甲", "丙"],
                    props=[{"ID": 1}, {"ID": 7}], styles=[{}, {"color": 5}])
    paths = str(before), str(after)
    expected = comparison.compare_native_files(*paths)
    assert expected["changed_ids"] == [2] and expected["unchanged_ids"] == [1]
    assert {"geometry", "ID", "color", "text"} <= set(expected["changes"][0]["changed_fields"])
    left, right = read_snapshot(before), read_snapshot(after)
    a, b = read_native(before), read_native(after)
    twin = bridge.root / "work" / "twin.wt"
    twin.write_bytes(before.read_bytes())
    identical = comparison.compare_native_files(str(before), str(twin))
    assert identical["bytes_equal"] and identical["records_equal"] and identical["total"] == 0
    clear_native_cache()
    with patch.object(Path, "open", side_effect=AssertionError("unexpected file I/O")), \
            patch.object(comparison, "read_snapshot", side_effect=AssertionError("unexpected reparse")):
        for kwargs in (dict(before_snapshot=left, after_snapshot=right),
                       dict(before_native_data=a, after_native_data=b),
                       dict(before_native_data=a, after_snapshot=right)):
            assert comparison.compare_native_files(*paths, **kwargs) == expected
    with patch.object(snapshot.ImmutableNativeSnapshot, "row_wkb", side_effect=AssertionError), \
            patch.object(snapshot.ImmutableNativeSnapshot, "row_attributes", side_effect=AssertionError):
        assert comparison.compare_native_files(str(before), str(twin)) == identical


def test_sql_content_cache_and_per_statement_progress_budget(bridge):
    path = publish(bridge, "sql.wt", [Point(0, 0)], props=[{"ID": 7, "岩性": "泥岩"}])
    other = publish(bridge, "new.wt", [Point(0, 0)], props=[{"ID": 7, "岩性": "砂岩"}])
    sql = 'SELECT __record_id, ID, "岩性" FROM features'
    original = binding(path)
    with patch.object(exchange, "_build_query_index", wraps=exchange._build_query_index) as build:
        cold = exchange.query_attributes(**original, sql=sql)
        assert cold["rows"] == [[1, 7, "泥岩"]]
        assert exchange.query_attributes(**original, sql=sql) == cold
        # Each short CTE costs over half the VM budget. An interrupted statement
        # must leave the very same cached connection ready for a fresh budget.
        cte = ("WITH RECURSIVE n(x) AS (VALUES(1) UNION ALL SELECT x+1 FROM n "
               "WHERE x<{}) SELECT sum(x) FROM n")
        for _ in range(2):
            with pytest.raises(BridgeError, match="SQL_QUERY_FAILED: interrupted"):
                exchange.query_attributes(**original, sql=cte.format(500000))
            for _ in range(2):
                assert exchange.query_attributes(**original, sql=cte.format(80000))["rows"] == [[3200040000]]
        build.assert_called_once()
        replace_same_stat(path, other.read_bytes())
        with pytest.raises(BridgeError, match="STALE_SOURCE"):
            exchange.query_attributes(**original, sql=sql)
        assert exchange.query_attributes(**binding(path), sql=sql)["rows"] == [[1, 7, "砂岩"]]
        assert build.call_count == 2
        clear_native_cache()
        exchange.query_attributes(**binding(path), sql=sql)
        assert build.call_count == 3


@pytest.mark.parametrize("sql", [
    "INSERT INTO features(ID) VALUES (8)", "UPDATE features SET ID=8", "DELETE FROM features",
    "ATTACH DATABASE ':memory:' AS other", "PRAGMA query_only=OFF", "SELECT load_extension('blocked')",
    "SELECT * FROM features; DELETE FROM features",
])
def test_sql_denies_unsafe_statements_on_cold_and_hot_connections(bridge, sql):
    path = publish(bridge, "guard.wt", [Point(1, 1)])
    args = binding(path)
    with patch.object(exchange, "_build_query_index", wraps=exchange._build_query_index) as build:
        for _ in range(2):
            with pytest.raises(BridgeError, match="SQL_QUERY_FAILED: (not authorized|You can only execute one)"):
                exchange.query_attributes(**args, sql=sql)
            assert exchange.query_attributes(**args, sql="SELECT ID FROM features")["rows"] == [[1]]
        build.assert_called_once()
    assert digest(path) == args["expected_sha256"]


def regions(count=100, split=10):
    return [box(0, 0, split, 10), box(split, 0, 20, 10)] + [
        box(20 * i, 0, 20 * i + 10, 10) for i in range(2, count)]


def test_wp_graph_local_shared_arc_and_full_fallback(bridge):
    path = publish(bridge, "original.wp", regions())
    before = read_native(path)
    graph = topology.build_wp_dependency_graph(*before)
    shared, = graph.region_to_arcs[1] & graph.region_to_arcs[2]
    assert graph.arc_to_regions[shared] == {1, 2}
    assert graph.shared_arcs == 1 and graph.rings == 100 and graph.orphan_arcs == 0
    assert all(shared in graph.node_to_arcs[n] for n in graph.arc_to_nodes[shared])
    assert graph.report() == topology.validate_wp_topology(path)
    local = publish(bridge, "local.wp", regions(split=9))
    after = read_native(local)
    updated = []
    with patch.object(topology, "validate_wp_topology", wraps=topology.validate_wp_topology) as full:
        report = topology.validate_wp_topology_incremental(
            before, after, before_graph=graph, changed_region_ids=[1], _graph_out=updated)
        full.assert_not_called()
    assert report == topology.validate_wp_topology(local)
    advanced, = updated
    assert shared in advanced.dirty_arcs and advanced.digest == digest(local)
    assert advanced.arc_points == topology.build_wp_dependency_graph(*after).arc_points
    assert advanced.arc_points[shared] != graph.arc_points[shared]
    assert graph.digest == digest(path)
    wide = regions()
    for i in range(2, 28):
        wide[i] = box(20 * i, 0, 20 * i + 9, 10)
    large = publish(bridge, "wide.wp", wide)
    with patch.object(topology, "validate_wp_topology", wraps=topology.validate_wp_topology) as full:
        report = topology.validate_wp_topology_incremental(
            before, read_native(large), before_graph=graph, changed_region_ids=[3])
        full.assert_called_once()
    assert report == topology.validate_wp_topology(large)


def damage_wp(bridge, fault):
    path = publish(bridge, "clean.wp", regions(40))
    before = read_native(path)
    graph = topology.build_wp_dependency_graph(*before)
    raw, sections = bytearray(before[0]), before[2]
    aid, = graph.region_to_arcs[1] & graph.region_to_arcs[2]
    entry = sections[3][0] + 24 * aid
    if fault == "node":
        # Keep the signed walks intact. Distinct coordinates now claim one node.
        start, end = graph.arc_to_nodes[aid]
        assert start != end and graph.arc_points[aid][0] != graph.arc_points[aid][-1]
        struct.pack_into("<i", raw, entry, end)
    elif fault == "walk":
        # The first i32 is a vertex count. Reverse the first signed arc only.
        count, offset = struct.unpack_from("<2i", raw, sections[8][0] + 40 + 1)
        assert count == 3
        pos = sections[1][0] + offset + 4
        struct.pack_into("<i", raw, pos, -struct.unpack_from("<i", raw, pos)[0])
    else:
        assert fault == "owner"
        struct.pack_into("<i", raw, entry + 8, 41)
    bad = bridge.root / "work" / f"{fault}.wp"
    bad.write_bytes(raw)
    return path, bad, before, graph


@pytest.mark.parametrize(("fault", "reason"), [
    ("walk", "TOPOLOGY: disconnected walk in region 1"),
    ("owner", "TOPOLOGY: dangling or inactive arc"),
])
def test_wp_incremental_does_not_trust_incomplete_edit_hints(bridge, fault, reason):
    _, bad, before, graph = damage_wp(bridge, fault)
    # Reuse the previously decoded geometry so a parser rejecting a bad owner
    # cannot mask a missing check in the native topology tables themselves.
    after = bad.read_bytes(), before[1], before[2]
    with pytest.raises(BridgeError, match=reason):
        topology.validate_wp_topology(bad, native_data=after)
    with pytest.raises(BridgeError, match=reason):
        topology.validate_wp_topology_incremental(
            before, after, before_graph=graph, changed_arc_ids=[], changed_region_ids=[30])


def test_wp_disagreeing_node_coordinates_are_reported_by_both_drc_paths(bridge):
    path, bad, _, _ = damage_wp(bridge, "node")
    full = drc.run_drc_audit([bad], before_files=[path], incremental=False)
    inc = drc.run_drc_audit_incremental([bad], before_files=[path])
    assert inc == full
    finding, = inc["violations"]
    assert finding["rule_id"] == "DRC_WP_ARC_TOPOLOGY"
    assert "NODE_TOPOLOGY: incident arc endpoints disagree" in finding["message"]


def test_wp_incremental_must_not_swallow_node_topology_error(bridge):
    _, bad, before, graph = damage_wp(bridge, "node")
    after = read_native(bad)
    with pytest.raises(BridgeError, match="NODE_TOPOLOGY: incident arc endpoints disagree"):
        topology.validate_wp_topology_incremental(before, after, before_graph=graph)


def assert_differential(before, after, changed_path, hints, modified):
    """Use a cold incremental run, a warm repeat and an independent full audit."""
    options = {"before_files": before, "changed_record_ids": {str(changed_path): hints}}
    clear_native_cache()
    with patch.object(drc, "_audit_layer", wraps=drc._audit_layer) as audit:
        inc = drc.run_drc_audit(after, incremental=True, **options)
    # Fallback to a complete second audit would also compare equal.
    partial = [c.args for c in audit.call_args_list if len(c.args) == 5 and c.args[3] is not None]
    assert len(partial) == 1 and partial[0][0].path == changed_path
    assert partial[0][4].modified_ids == modified
    assert partial[0][4].hints == set(hints) < modified
    assert drc.run_drc_audit_incremental(after, **options) == inc
    clear_native_cache()
    full = drc.run_drc_audit(after, before_files=before, incremental=False)
    assert inc == full
    violations = full["violations"]
    summary = drc.run_drc_audit_incremental(after, summary_only=True, **options)
    assert summary["files"] == full["files"] and summary["violations"] == []
    assert summary["summary"] == {
        **full["summary"], "summary_only": True, "total_violations": len(violations),
        "returned_violations": 0, "by_rule": dict(Counter(v["rule_id"] for v in violations)),
        "by_category": dict(Counter(v["category"] for v in violations))}
    for start in range(0, len(violations) + 3, 2):
        page = drc.run_drc_audit_incremental(after, violation_offset=start, violation_limit=2, **options)
        expected = violations[start:start + 2]
        end = start + len(expected)
        assert page["files"] == full["files"] and page["violations"] == expected
        assert page["summary"] == {
            **full["summary"], "total_violations": len(violations), "returned_violations": len(expected),
            "violation_offset": start, "next_violation_offset": end if end < len(violations) else None}
    return [row for row in violations if row["category"] == "topology"]


def square_edges():
    edges = []
    for i in range(25):
        ring = list(box(i * 20, 0, i * 20 + 10, 10).exterior.coords)
        edges.extend(LineString([a, b]) for a, b in zip(ring, ring[1:]))
    return edges


def test_incremental_drc_line_crossing_t_overlap_and_dangles_then_repair(bridge):
    edges = square_edges()
    broken = edges.copy()
    broken[4] = LineString([(5, -2), (5, 2)])
    broken[12] = LineString([(45, 0), (45, 4)])
    broken[20] = LineString([(82, 0), (88, 0)])
    broken[28] = LineString([(145, -4), (145, -3)])
    clean = publish(bridge, "network.wl", edges)
    bad = publish(bridge, "broken.wl", broken)
    changed = {5, 13, 21, 29}
    violations = assert_differential([clean], [bad], bad, [5], changed)
    pairs = {(row["rule_id"], tuple(row["record_ids"])) for row in violations}
    assert {("DRC_LINE_CROSSING", (4, 5)), ("DRC_UNNODED_JUNCTION", (12, 13)),
            ("DRC_LINE_OVERLAP", (20, 21)), ("DRC_DANGLE", (29,))} <= pairs
    assert [v["coords"] for v in violations if v["record_ids"] == [29]] == [[145, -4], [145, -3]]
    assert assert_differential([bad], [clean], clean, [29], changed) == []


def test_one_percent_line_edit_preserves_remote_findings_and_remaps_their_path(bridge):
    edges = square_edges()
    edges[96] = LineString([(465, -2), (465, 2)])
    prior = publish(bridge, "prior.wl", edges)
    edges[4] = LineString([(5, -2), (5, 2)])
    current = publish(bridge, "current.wl", edges)
    findings = assert_differential([prior], [current], current, [], {5})
    assert all(v["file"] == str(current) for v in findings)
    assert [v["record_ids"] for v in findings if v["rule_id"] == "DRC_LINE_CROSSING"] == [[4, 5], [96, 97]]
    repaired = assert_differential([current], [prior], prior, [], {5})
    assert [v["record_ids"] for v in repaired if v["rule_id"] == "DRC_LINE_CROSSING"] == [[96, 97]]


def test_clear_native_cache_evicts_snapshot_spatial_tree_and_audit_baseline(bridge):
    path = publish(bridge, "tree.wl", square_edges())
    snap = read_snapshot(path)
    tree = get_layer_strtree(path, snap.blob_sha256, snap.geometries)
    assert get_layer_strtree(path, snap.blob_sha256, snap.geometries) is tree
    baseline = drc.run_drc_audit([path])
    with patch.object(drc, "_audit_layer", wraps=drc._audit_layer) as build:
        warm = drc.run_drc_audit_incremental([path], before_files=[path])
        build.assert_not_called()
        clear_native_cache()
        assert snapshot_cache_stats()["entries"] == 0
        cold = drc.run_drc_audit_incremental([path], before_files=[path])
        build.assert_called_once()
    assert warm == cold and cold["violations"] == baseline["violations"] == []
    fresh = read_snapshot(path)
    assert fresh is not snap and get_layer_strtree(path, fresh.blob_sha256, fresh.geometries) is not tree


def test_incremental_drc_polygon_shared_boundary_overlap_and_sliver_then_repair(bridge):
    clean = publish(bridge, "units.wp", regions())
    edited = regions(split=9)
    edited[5] = box(85, 5, 95, 15)
    edited[8] = box(160, 0, 160.01, 10)
    bad = publish(bridge, "sliver.wp", edited)
    assert topology.validate_wp_topology(bad)["shared_arcs"] == 1
    changed = {1, 2, 6, 9}
    violations = assert_differential([clean], [bad], bad, [1], changed)
    assert [(v["rule_id"], v["record_ids"]) for v in violations] == [
        ("DRC_POLYGON_OVERLAP", [5, 6]), ("DRC_SLIVER", [9])]
    assert assert_differential([bad], [clean], clean, [6], changed) == []


def test_incremental_drc_moved_annotation_old_and_new_owners_then_repair(bridge):
    polygons = regions()
    areas = publish(bridge, "areas.wp", polygons)
    labels = [g.centroid for g in polygons]
    texts = [f"单元{i}" for i in range(100)]
    clean = publish(bridge, "labels.wt", labels, texts=texts)
    labels[1], labels[4] = Point(-5, -5), labels[6]
    bad = publish(bridge, "moved.wt", labels, texts=texts)
    before = [areas, {**binding(clean), "role": "labels"}]
    after = [areas, {**binding(bad), "role": "labels"}]
    violations = assert_differential(before, after, bad, [2], {2, 5})
    assert [(v["rule_id"], v["record_ids"]) for v in violations] == [
        ("DRC_LABEL_OUTSIDE", [2]), ("DRC_UNLABELLED_POLYGON", [2]),
        ("DRC_UNLABELLED_POLYGON", [5]), ("DRC_MULTIPLE_LABELS", [7])]
    assert violations[-1]["label_record_ids"] == [5, 7] and violations[-1]["label_file"] == str(bad)
    assert assert_differential(after, before, clean, [5], {2, 5}) == []


def test_drc_rejects_invalid_paging_and_physical_hints(bridge):
    path = publish(bridge, "valid.wt", [Point(1, 2)])
    for options in ({"violation_limit": -1}, {"violation_offset": True}, {"summary_only": 1},
                    {"changed_record_ids": {path.name: [0]}}, {"changed_record_ids": {path.name: [False]}}):
        with pytest.raises(BridgeError, match="INVALID_TOOL_ARGUMENTS"):
            drc.run_drc_audit_incremental([path], before_files=[path], **options)


def test_rtree_float32_containment_miss_and_exact_shifted_overlap(bridge):
    xmin, xmax = X - .25, X + .25
    window = (xmin, Y - .25, xmax, Y + .25)
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE VIRTUAL TABLE raw USING rtree(id, minX, maxX, minY, maxY)")
        db.execute("INSERT INTO raw VALUES (1,?,?,?,?)", (X, X, Y, Y))
        lo, hi = db.execute("SELECT minX, maxX FROM raw").fetchone()
        assert lo < xmin < X < xmax < hi
        assert db.execute("SELECT id FROM raw WHERE minX>=? AND maxX<=? AND minY>=? AND maxY<=?",
                          (xmin, xmax, window[1], window[3])).fetchall() == []

    # Point 4 lies just outside the left edge but within one local Float32 ULP.
    coords = [(X, Y), (xmin, Y), (xmax, Y), (xmin - 1e-7, Y), (X, Y + .26), (X + 40000, Y)]
    source = publish(bridge, "narrow.wt", [Point(*xy) for xy in coords], modern=True)
    snap = read_snapshot(source)
    assert snap.effective_crs.to_epsg() == 4528
    db_path = bridge.root / "work" / "narrow.spatial.sqlite3"
    data = [{"sheet_id": "zone40", "layers": {"wt": {
        **binding(source), "geometries": snap.geometries, "record_ids": snap.ids,
        "sidecar_sha256": digest(sidecar_path(source))}}}]
    ledger = sha256(codec.compact_json_bytes(binding(source))).hexdigest()
    report = TwoLevelSpatialIndex.build(db_path, "narrow", ledger, data, crs_wkt=snap.effective_crs.to_wkt())
    assert report["db_sha256"] == digest(db_path) and report["feature_count"] == len(coords)
    with TwoLevelSpatialIndex.open(db_path) as tree, closing(sqlite3.connect(db_path)) as db:
        assert tree.verify_ledger("narrow", ledger) and not tree.verify_ledger("narrow", "0" * 64)
        ox, oy = tree.origin
        assert (ox, oy) == report["origin"] and 40_500_000 < ox < 40_540_002
        rows = db.execute("SELECT minX,maxX,minY,maxY,full_minx,full_miny FROM feature_rtree ORDER BY id")
        for (low, high, bottom, top, x, y), expected in zip(rows, coords, strict=True):
            assert (x, y) == expected
            assert low < x - ox < high and bottom < y - oy < top
        assert db.execute("SELECT maxX FROM feature_rtree WHERE record_id=4").fetchone()[0] >= xmin - ox
        assert tree.query_features(window) == {(0, "wt"): [0, 1, 2]}
        assert tree.query_features(window, kind="wl") == {}
        for bounds in (window, (X, Y, X, Y), (xmin, Y, xmax, Y),
                       (xmax + 1e-7, Y, xmax + .1, Y), (X - 2, Y - 1, X + 50000, Y + 1)):
            a, b, c, d = bounds
            expected = [(0, "wt", i, i + 1) for i, (x, y) in enumerate(coords) if a <= x <= c and b <= y <= d]
            assert tree.query_records(bounds) == expected
        with pytest.raises(ValueError, match="finite, ordered"):
            tree.query_sheets((xmax, Y, xmin, Y))


@pytest.fixture
def atlas(bridge):
    codes = map_sheets("index", {"points": [(119.99, 26.01), (120.01, 26.01)], "scale": 50000},
                       {"definition": "EPSG:4490", "axis_order": "xy"})["sheets"]
    east, north = Transformer.from_crs(4490, 4528, always_xy=True).transform(120, 26.01)
    sheets = []
    for code, direction, name, unit in zip(codes, [-1, 1], ["west", "east"], ["泥岩", "砂岩"], strict=True):
        x = east + direction * 120
        geometries = {
            "wt": [Point(x + 40, north), Point(x, north)],
            "wl": [LineString([(x - 10, north), (x + 10, north)])],
            "wp": [box(x - 6, north - 6, x + 6, north + 6)],
        }
        layers = {}
        for kind, geoms in geometries.items():
            props = [{"ID": i + 7, "岩性": unit} for i in range(len(geoms))]
            layers[kind] = binding(publish(bridge, f"{name}.{kind}", geoms, props=props, modern=True))
        sheets.append({"sheet_id": code["code"], "layers": layers})
    info = dbs.build_multisheet_library(bridge.root, "atlas", sheets)
    index = Path(info["spatial_index"])
    assert index == Path(info["index"]).with_suffix(".spatial.sqlite3") and index.is_file()
    assert info["index_sha256"] == digest(Path(info["index"]))
    bounds = [east + 115, north - 5, east + 125, north + 5]
    with TwoLevelSpatialIndex.open(index) as tree:
        assert tree.verify_ledger("atlas", info["index_sha256"])
        assert tree.query_sheets(bounds) == [1]
        assert tree.query_records(bounds) == [(1, "wt", 1, 2), (1, "wl", 0, 1), (1, "wp", 0, 1)]
    return sheets, index, bounds


def export_window(bridge, bounds, name):
    return dbs.export_multisheet_window(bridge.root, "atlas", bounds, f"deliverables/{name}")


def window_contents(result):
    contents = {}
    for kind in ("wt", "wl", "wp"):
        path = Path(result["output_dir"]) / f"window.{kind}"
        data = read_features(**binding(path))
        assert CRS.from_wkt(data["source"]["crs_wkt"]).to_epsg() == 4528
        contents[kind] = data["collection"]["features"]
    return contents


def test_dbs_sparse_empty_and_unindexed_windows_are_exact(bridge, atlas):
    sheets, index, bounds = atlas
    allowed = [v["file"] for v in sheets[1]["layers"].values()]
    with patch.object(dbs, "_read_layer", wraps=dbs._read_layer) as spy:
        indexed = export_window(bridge, bounds, "indexed")
        assert [c.args[1]["file"] for c in spy.call_args_list] == allowed
        assert indexed["record_counts"] == {"wt": 1, "wl": 1, "wp": 1}
        assert indexed["lineage"] == {
            k: [{"sheet_id": sheets[1]["sheet_id"], "source_record_id": 2 if k == "wt" else 1,
                 "output_record_id": 1}] for k in ("wt", "wl", "wp")}
        features = window_contents(indexed)
        assert features["wt"][0]["properties"] == {"ID": 8, "岩性": "砂岩"}
        assert features["wl"][0]["geometry"]["coordinates"][0][0] == bounds[0]
        assert features["wl"][0]["geometry"]["coordinates"][-1][0] == bounds[2]
        spy.reset_mock()
        empty = export_window(bridge, [0, 0, 1, 1], "empty")
        spy.assert_not_called()
        assert empty["record_counts"] == {"wt": 0, "wl": 0, "wp": 0}
        assert empty["lineage"] == {} and empty["files"] == []
        index.unlink()
        for name in ("missing", "corrupt"):
            if name == "corrupt":
                index.write_bytes(b"broken sqlite header")
            spy.reset_mock()
            clear_native_cache()
            scan = export_window(bridge, bounds, name)
            assert Counter(c.args[1]["file"] for c in spy.call_args_list) == Counter(
                v["file"] for s in sheets for v in s["layers"].values())
            assert scan["record_counts"] == indexed["record_counts"]
            assert scan["lineage"] == indexed["lineage"]
            assert window_contents(scan) == features


@pytest.mark.parametrize(("target", "error"), [("main", "STALE_SOURCE"), ("sidecar", "CRS_SIDECAR_STALE")])
def test_dbs_checks_skipped_sheet_even_on_receipt_replay(bridge, atlas, target, error):
    sheets, _, bounds = atlas
    export_window(bridge, bounds, "existing")
    path = Path(sheets[0]["layers"]["wt"]["file"])
    if target == "sidecar":
        path = sidecar_path(path)
    data = bytearray(path.read_bytes())
    data[-1] ^= 1
    replace_same_stat(path, data)
    with patch.object(dbs, "_read_layer", wraps=dbs._read_layer) as spy:
        for label in ("existing", "unpublished"):
            with pytest.raises(BridgeError, match=error):
                export_window(bridge, bounds, label)
        spy.assert_not_called()
    assert not (bridge.root / "deliverables" / "unpublished").exists()


@pytest.mark.parametrize(("mode", "geometry"), [
    ("full", {"type": "LineString", "coordinates": ((1., 2.), (7., 10.))}),
    ("bbox", [1., 2., 7., 10.]), ("centroid", [4., 6.]), ("none", None),
])
def test_feature_geometry_projection_and_compact_equivalence(bridge, mode, geometry):
    path = publish(bridge, "fault.wl", [LineString([(1, 2), (7, 10)])],
                   props=[{"ID": 9, "CODE": "K", "岩性": "砂岩"}])
    args = {**binding(path), "fields": ["岩性", "CODE"], "geometry_mode": mode, "include_style": False}
    feature, = read_features(**args)["collection"]["features"]
    assert feature == {"type": "Feature", "id": "1", "geometry": geometry,
                       "properties": {"岩性": "砂岩", "CODE": "K"}}
    compact = read_features(**args, compact=True)
    assert compact["columns"] == ["岩性", "CODE"] and compact["rows"] == [["砂岩", "K"]]
    assert compact["ids"] == [1] and "styles" not in compact
    if mode == "none":
        assert "geometries" not in compact and "geometry_mode" not in compact
    else:
        assert compact["geometries"] == [geometry] and compact["geometry_mode"] == mode


@pytest.fixture
def hundred_points(bridge):
    return publish(bridge, "points.wt", [Point(X + i, Y + i) for i in range(100)], modern=True,
                   props=[{"ID": 100 + i, "岩性": "凝灰岩", "CODE": "K"} for i in range(100)])


def test_feature_wire_bytes_and_bridge_inspection_options(bridge, hundred_points):
    path = hundred_points
    args = binding(path)
    default = read_features(**args)
    projected = read_features(**args, compact=True, fields=["ID"], geometry_mode="none", include_style=False)
    summary = read_features(**args, summary_only=True)
    assert default["returned"] == projected["returned"] == summary["count"] == 100
    assert default["collection"]["features"][0]["style"]["point_type"] == 1
    assert projected["columns"] == ["ID"] and projected["ids"] == list(range(1, 101))
    assert projected["rows"] == [[v] for v in range(100, 200)]
    assert {"styles", "geometries", "collection"}.isdisjoint(projected)
    assert summary["summary_only"] is True and summary["sample_record_ids"] == list(range(1, 11))
    assert summary["returned"] == 0 and {"collection", "rows", "ids"}.isdisjoint(summary)
    assert summary["source"]["bounds"] == [X, Y, X + 99, Y + 99]
    assert summary["source"]["crs_epsg"] == 4528
    sizes = [len(codec.compact_json_bytes(v)) for v in (default, projected, summary)]
    assert sizes[0] > 10 * sizes[1] and sizes[0] > 50 * sizes[2], sizes

    full = bridge.inspect(str(path), limit=100)
    assert len(full["rows"]) == 100 and "style" in full["rows"][0]
    page = bridge.inspect(str(path), fields=["CODE"], offset=98, limit=1, compact=True, include_style=False)
    assert "warnings" not in page and page["next_offset"] == 99
    assert page["rows"] == [{"record_id": 99, "attributes": {"CODE": "K"}, "valid": True,
                             "geometry_type": "Point", "bounds": [X + 98, Y + 98] * 2}]
    meta = bridge.inspect(str(path), summary_only=True)
    assert meta["rows"] == [] and meta["next_offset"] is None and meta["count"] == 100
    assert meta["sample_record_ids"] == summary["sample_record_ids"]
    assert meta["sha256"] == args["expected_sha256"] and meta["bounds"] == summary["source"]["bounds"]
    for fields in (["ID", "MISSING"], "CODE", [1]):
        with pytest.raises(BridgeError, match="INVALID_FIELD"):
            read_features(**args, fields=fields, summary_only=True)
        with pytest.raises(BridgeError, match="INVALID_FIELD"):
            bridge.inspect(str(path), fields=fields, summary_only=True)
    with pytest.raises(BridgeError, match="INVALID_GEOMETRY_MODE"):
        read_features(**args, geometry_mode="envelope", compact=True)


def test_job_result_projection_in_sqlite_and_compact_server(tmp_path):
    payload = {"records": ["第四系" * 1024] * 32}
    with closing(JobManager(tmp_path)) as jobs:
        job = jobs.submit("report", lambda: payload, request_id="large")
    full, = jobs.list_jobs()
    small, = jobs.list_jobs(include_result=False)
    assert full["state"] == "SUCCEEDED" and full["result"] == payload
    assert full["job_id"] == small["job_id"] == job["job_id"]
    assert small["result"] is None and small["result_omitted"] is True and small["has_result"] is True
    with closing(sqlite3.connect(jobs.db_path)) as db:
        stored, = db.execute("SELECT result_json FROM jobs WHERE job_id=?", (job["job_id"],)).fetchone()
    assert small["result_bytes"] == len(stored.encode("utf-8")) > 250_000
    assert jobs.list_jobs(limit=0, include_result=False) == []
    with pytest.raises(BridgeError, match="INVALID_TOOL_ARGUMENTS"):
        jobs.list_jobs(include_result=0)
    server = build_server(tmp_path, "compact")
    for options, expected in (({}, full), ({"include_result": False}, small)):
        actual = asyncio.run(server.call_tool("mapgis_job_manage", {"action": "list", **options}))
        assert actual == {"jobs": [expected]}


def check_link(root, envelope, kind):
    assert envelope["offloaded"] is True
    link = envelope["resource_link"]
    path = root / "work" / "mcp-payloads" / (link["sha256"] + ".json")
    assert link == {"sha256": digest(path), "bytes": path.stat().st_size, "path": str(path),
                    "uri": path.as_uri(), "type": "resource_link", "mimeType": "application/json", "kind": kind}
    assert envelope["read_via"]["arguments"]["read_spill"]["sha256"] == link["sha256"]
    return path


def test_spill_threshold_complete_pages_integrity_and_input_validation(tmp_path):
    items = [{"id": i, "属性": f"灰岩{i}"} for i in range(53)]
    payload = {"collection": {"features": items}, "count": len(items)}
    raw = codec.compact_json_bytes(payload)
    for threshold in (None, 0, len(raw)):
        assert codec.maybe_spill(tmp_path, payload, threshold_bytes=threshold) is payload
    assert not (tmp_path / "work").exists()
    envelope = codec.maybe_spill(tmp_path, payload, threshold_bytes=len(raw) - 1)
    assert envelope == codec.spill_payload(tmp_path, payload)
    path = check_link(tmp_path, envelope, "tool_result")
    assert path.read_bytes() == raw
    key = digest(path)
    assert envelope["summary"] == {"key": "collection.features", "count": 53, "total": 53}
    for offset in (0, 20, 40, 53):
        page = codec.read_spilled_payload(tmp_path, key, offset=offset, limit=20)
        expected = items[offset:offset + 20]
        assert page == {"key": "collection.features", "sha256": key, "offset": offset,
                        "items": expected, "total": 53, "returned": len(expected),
                        "next_offset": offset + 20 if offset < 40 else None}
    for opts in ({"limit": 0}, {"limit": 101}, {"offset": -1}, {"key": "count"}):
        with pytest.raises(BridgeError, match="INVALID_TOOL_ARGUMENTS"):
            codec.read_spilled_payload(tmp_path, key, **opts)
    for invalid in ("../" + key, "..\\" + key, "a" * 63, "F" * 64, "g" * 64, key + ".json"):
        with pytest.raises(BridgeError, match="INVALID_TOOL_ARGUMENTS"):
            codec.read_spilled_payload(tmp_path, invalid)
    replace_same_stat(path, raw.replace(b'"id":0', b'"id":9'))
    with pytest.raises(BridgeError, match="PAYLOAD_CORRUPT"):
        codec.read_spilled_payload(tmp_path, key, offset=40)


def test_spill_utf8_chunks_reassemble_across_page_boundaries(tmp_path):
    payload = {"memo": "古生界地层" * 3000}
    key = codec.spill_payload(tmp_path, payload)["resource_link"]["sha256"]
    pages = [codec.read_spilled_payload(tmp_path, key, offset=i, limit=1) for i in range(4)]
    assert all(p["format"] == "json_chunks" and p["total"] == 4 for p in pages)
    assert [p["next_offset"] for p in pages] == [1, 2, 3, None]
    assert json.loads("".join(p["items"][0] for p in pages)) == payload


def test_compact_mcp_batch_refs_spilled_producer_paging_and_read_only(bridge, hundred_points):
    path = hundred_points
    server = build_server(bridge.root, "compact")

    def batch(**arguments):
        return asyncio.run(server.call_tool("mapgis_run_plan", {"action": "batch", "arguments": arguments}))

    meta = {"id": "meta", "op_id": "file.inspect", "arguments": {"file": str(path), "summary_only": True}}
    read = {"id": "page", "op_id": "mapgis_read_features", "arguments": {
        "file": {"$ref": "meta.path"}, "expected_sha256": {"$ref": "meta.sha256"},
        "limit": 100, "geometry_mode": "none", "include_style": False, "fields": ["ID", "岩性"]}}
    selected = {"id": "pick", "op_id": "mapgis_read_features", "arguments": {
        "file": {"$ref": "meta.path"}, "expected_sha256": {"$ref": "page.source.sha256"},
        "record_ids": [{"$ref": "meta.sample_record_ids.3"}], "fields": ["ID"]}}
    request = dict(steps=[meta, read, selected], compact=True, read_only=True)
    direct = batch(**request)
    assert direct["step_count"] == direct["succeeded"] == 3 and direct["parallel"] is False
    assert [s["id"] for s in direct["steps"]] == ["meta", "page", "pick"]
    assert direct["steps"][1]["result"]["returned"] == 100
    assert direct["steps"][2]["result"]["rows"] == [[103]]
    assert batch(steps=[meta, {**meta, "id": "second"}])["parallel"] is True

    spilled = batch(**request, spill_threshold_bytes=128)
    outer = check_link(bridge.root, spilled, "batch")
    assert spilled["summary"]["total"] == 3
    for index, step in enumerate(direct["steps"]):
        page = batch(read_spill={"sha256": digest(outer), "offset": index, "limit": 1})
        assert page["key"] == "steps" and page["total"] == 3 and page["returned"] == 1
        assert page["next_offset"] == (index + 1 if index < 2 else None)
        record, = page["items"]
        assert record["id"] == step["id"]
        nested = check_link(bridge.root, record["result"], step["op_id"])
        assert nested.read_bytes() == codec.compact_json_bytes(step["result"])
        if index == 1:
            tail = batch(read_spill={"sha256": digest(nested), "offset": 98, "limit": 5})
            assert tail["returned"] == 2 and tail["total"] == 100 and tail["next_offset"] is None
            assert [row["properties"]["ID"] for row in tail["items"]] == [198, 199]

    for source in (str(path), {"$ref": "meta.path"}):
        mutate = {"id": "write", "op_id": "mapgis_make_work_copy",
                  "arguments": {"source": source, "request_id": "forbidden"}}
        refused = batch(steps=[meta, mutate], read_only=True)
        assert refused.isError and refused.structuredContent["error_code"] == "INVALID_TOOL_ARGUMENTS"
        assert not (bridge.root / "deliverables" / "workspaces" / "forbidden").exists()
    forward = batch(steps=[read, meta])
    assert forward.isError and forward.structuredContent["error_code"] == "INVALID_TOOL_ARGUMENTS"


def plan_spec(name, nodes):
    return {"plan_id": name, "crs": "EPSG:4528", "unit": "m", "scale": 50000, "nodes": nodes}


def copy_chain(path):
    nodes = []
    source = {"source_file": str(path), "expected_sha256": digest(path)}
    for name in ("first", "second", "third", "last"):
        nodes.append({"id": name, "op": "work.copy", "inputs": [{"role": "source", **source}],
                      "params": {"name": name + ".wt"}})
        source = {"from_node": name, "output_key": "file"}
    return plan_spec("chain", nodes)


def test_mapplan_hot_cache_avoids_all_input_materialization(bridge):
    path = publish(bridge, "seed.wt", [Point(X, Y)], modern=True)
    engine = MapPlanEngine(bridge.root)
    spec = copy_chain(path)
    with patch.object(engine, "_resolve", wraps=engine._resolve) as resolve, \
            patch.object(engine, "_materialize", wraps=engine._materialize) as materialize, \
            patch.object(engine.store, "copy_to", wraps=engine.store.copy_to) as copy_to:
        cold = engine.apply(spec, max_workers=4)
        assert cold["executed_nodes"] == ["first", "second", "third", "last"]
        assert resolve.call_count == 4
        assert sum("inputs" in c.args[1].parts for c in materialize.call_args_list) == 4
        assert copy_to.call_count >= 8
        resolve.reset_mock()
        materialize.reset_mock()
        copy_to.reset_mock()
        hot = engine.apply(spec, max_workers=4)
        assert hot["reused_nodes"] == cold["executed_nodes"] and hot["executed_nodes"] == []
        assert hot["completed"] == cold["completed"]
        resolve.assert_not_called()
        # _visible still verifies the previously published outputs.
        assert all("inputs" not in c.args[1].parts for c in materialize.call_args_list)
        copy_to.assert_not_called()
    out = Path(hot["completed"]["last"]["paths"]["file"])
    assert digest(out) == digest(path) and read_snapshot(out).effective_crs.to_epsg() == 4528
    spec["nodes"][-1]["params"]["name"] = "changed.wt"
    changed = engine.apply(spec, max_workers=4)
    assert changed["executed_nodes"] == ["last"] and changed["reused_nodes"] == ["first", "second", "third"]
    path.write_bytes(path.read_bytes() + b"!")
    with pytest.raises(BridgeError, match="STALE_SOURCE"):
        engine.apply(spec, max_workers=4)


def report_node(name, *parents, session=None):
    return {"id": name, "op": "drc.audit", "params": {"tag": name},
            "inputs": [{"role": p, "from_node": p, "output_key": "report"} for p in parents],
            "effect": {"exclusive_session": session}}


def test_mapplan_parallel_level_exclusive_nodes_and_dependency_barrier(bridge):
    engine = MapPlanEngine(bridge.root)
    parallel = ["a", "b", "c", "d"]
    exclusive = ["x", "y"]
    level = parallel + exclusive
    spec = plan_spec("waves", [report_node(k) for k in parallel] + [
        report_node("x", session="one"), report_node("y", session="two"), report_node("join", *level)])
    gate = threading.Barrier(4, timeout=15)
    lock = threading.Lock()
    active, finished, threads, trace = set(), set(), set(), []

    def execute(node, inputs, ctx):
        with lock:
            trace.append((node.id, active.copy()))
            active.add(node.id)
            if node.id in parallel:
                threads.add(threading.get_ident())
        try:
            if node.id in parallel:
                gate.wait()
            elif node.id == "join":
                with lock:
                    assert finished == set(level)
                assert [json.loads(item.path.read_bytes())["node"] for item in inputs] == level
            return {"report": {"node": node.id}}
        finally:
            with lock:
                active.remove(node.id)
                finished.add(node.id)

    result = engine.apply(spec, executor=execute, max_workers=4)
    assert len(threads) == 4 and max(len(other) for _, other in trace) == 3
    assert all(not other for k, other in trace if k in exclusive)
    assert all(not set(exclusive).intersection(other) for _, other in trace)
    assert trace[-1] == ("join", set()) and result["status"] == "COMPLETE"
    assert result["executed_nodes"] == result["topological_order"] == level + ["join"]
    bad = plan_spec("conflict", [report_node(k, session="same") for k in exclusive])
    with pytest.raises(BridgeError, match="PLAN_EXCLUSIVE_SESSION"):
        engine.apply(bad, executor=execute, max_workers=4)
    assert len(trace) == 7


def test_mapplan_failure_commits_only_topological_prefix_and_resumes_suffix(bridge):
    engine = MapPlanEngine(bridge.root)
    spec = plan_spec("interrupted", [report_node("a"), report_node("b"), report_node("c"),
                                     report_node("child", "a", "b", "c")])
    gate = threading.Barrier(3, timeout=15)
    c_finished = threading.Event()

    def interrupt(node, inputs, ctx):
        assert node.id in ("a", "b", "c")
        gate.wait()
        if node.id == "b":
            assert c_finished.wait(15)
            raise RuntimeError("fault at b")
        if node.id == "c":
            c_finished.set()
        return {"report": {"node": node.id, "run": 1}}

    with pytest.raises(RuntimeError, match="fault at b"):
        engine.apply(spec, executor=interrupt, max_workers=4)
    directory = engine.directory / "interrupted"
    state = json.loads((directory / "state.json").read_bytes())
    assert state["status"] == "INTERRUPTED" and state["interruption"]["node"] == "b"
    assert list(state["completed"]) == ["a"]
    assert json.loads((directory / "cache_index.json").read_bytes()) == {
        state["completed"]["a"]["cache_key"]: state["completed"]["a"]["outputs"]}
    assert {p.name for p in (directory / "outputs").iterdir()} == {"a"}
    assert not (directory / "runs" / "child").exists()

    def finish(node, inputs, ctx):
        assert node.id != "a"
        if node.id == "child":
            assert [json.loads(v.path.read_bytes())["run"] for v in inputs] == [1, 2, 2]
        return {"report": {"node": node.id, "run": 2}}

    fixed = engine.resume("interrupted", executor=finish, max_workers=4)
    assert fixed["reused_nodes"] == ["a"] and fixed["executed_nodes"] == ["b", "c", "child"]
    assert fixed["status"] == "COMPLETE" and fixed["completed"]["a"] == state["completed"]["a"]


@pytest.fixture
def crashed_plan(bridge, monkeypatch):
    """Interrupt *after* a real append but before the next checkpoint replaces the journal."""
    path = publish(bridge, "checkpoint.wt", [Point(X, Y)], modern=True)
    engine = MapPlanEngine(bridge.root)
    spec = copy_chain(path)
    partial = engine.apply(spec, fault_inject_node="second")
    assert list(partial["completed"]) == ["first"]
    append = map_plan._append_journal

    class PowerLoss(BaseException):
        pass

    def crash(folder, entry):
        append(folder, entry)
        if entry["node_id"] == "third":
            raise PowerLoss

    with monkeypatch.context() as context:
        context.setattr(map_plan, "_append_journal", crash)
        with pytest.raises(PowerLoss):
            engine.resume("chain")
    folder = engine.directory / "chain"
    state = json.loads((folder / "state.json").read_bytes())
    journal = folder / "journal.jsonl"
    entries = [json.loads(row) for row in journal.read_bytes().splitlines()]
    assert list(state["completed"]) == ["first"] and state["status"] == "RUNNING"
    assert [r["node_id"] for r in entries] == ["second", "third"]
    assert all(digest(Path(row["paths"]["file"])) == digest(path) for row in entries)
    return engine, journal, entries


def test_mapplan_journal_replays_committed_prefix_ignores_torn_tail(crashed_plan):
    engine, journal, entries = crashed_plan
    with journal.open("ab") as stream:
        stream.write(b'{"node_id":"last","outputs":')
    with patch.object(engine, "_execute", wraps=engine._execute) as execute:
        result = engine.resume("chain", max_workers=4)
        execute.assert_called_once()
        assert execute.call_args.args[0].id == "last"
    assert result["resumed"] and result["status"] == "COMPLETE"
    assert result["reused_nodes"] == ["first", "second", "third"] and result["executed_nodes"] == ["last"]
    for entry in entries:
        assert result["completed"][entry["node_id"]]["outputs"] == entry["outputs"]
    assert not journal.exists()
    sealed = json.loads((journal.parent / "state.json").read_bytes())
    assert sealed["completed"] == result["completed"] and sealed["status"] == "COMPLETE"


@pytest.mark.parametrize("fault", ["json", "gap", "spec", "cache_key", "object"])
def test_mapplan_journal_rejects_corrupt_complete_records(crashed_plan, fault):
    engine, journal, entries = crashed_plan
    if fault == "gap":
        entries.pop(0)
    elif fault == "spec":
        entries[0]["spec_sha256"] = "0" * 64
    elif fault == "cache_key":
        entries[1]["cache_key"] = "0" * 64
    elif fault == "object":
        entries[1]["outputs"]["file"]["sha256"] = "0" * 64
    raw = b"".join(codec.compact_json_bytes(row) + b"\n" for row in entries)
    if fault == "json":
        raw += b"{broken}\n"
    journal.write_bytes(raw)
    state = journal.parent / "state.json"
    before = state.read_bytes()
    with pytest.raises(BridgeError, match="PLAN_CHECKPOINT_CORRUPT: invalid plan journal"):
        engine.resume("chain", max_workers=4)
    assert state.read_bytes() == before and journal.read_bytes() == raw
    assert not (journal.parent / "runs" / "last").exists()


@pytest.fixture
def native_stub(bridge, monkeypatch):
    """Keep real ABI hashing, snapshots, leases, status routing and retirement.

    Substitute the OS host boundary only. Isolate the registry so even the
    global close test cannot close a session owned by a different test.
    """
    executable = bridge.root / "work" / "worker.bin"
    dll = bridge.root / "work" / "library.bin"
    executable.write_bytes(b"test worker")
    dll.write_bytes(b"test ABI")
    buffers = []

    class Buffer:
        def __init__(self, exe, library, state, folder):
            assert (exe, library) == (executable, dll)
            self.path = Path(state["checkpoint"])
            assert self.path.parent == folder and self.path.is_file()
            self.active = len(read_snapshot(self.path).ids)
            self.started = 1.0
            self.desktop = SimpleNamespace(name="stub")
            self.process = SimpleNamespace(pid=10000 + len(buffers), returncode=None,
                                           poll=lambda: self.process.returncode)
            self.requests = []
            buffers.append(self)

        def ask(self, operation):
            assert self.process.poll() is None and operation == "status"
            self.requests.append(operation)
            return {"active": self.active, "revision": 0}

        def close(self):
            assert self.process.returncode is None
            self.process.returncode = 0

    def forbid_process(*args, **kwargs):
        pytest.fail("unexpected native launch")

    monkeypatch.setattr(worker_pool, "_warm_pools", {})
    monkeypatch.setattr(worker_pool, "_NativeBuffer", Buffer)
    monkeypatch.setattr(worker_pool, "_guard_owned_process", lambda process: nullcontext())
    monkeypatch.setattr(worker_pool._Slot, "rss_mb", lambda slot: 4.0)
    monkeypatch.setattr(worker_pool, "backend_configuration", lambda root: (executable, dll))
    monkeypatch.setattr(backend, "backend_configuration", lambda root: (executable, dll))
    monkeypatch.setattr(backend, "_run_child", forbid_process)
    monkeypatch.setattr(worker_pool, "_invoke", forbid_process)
    try:
        yield SimpleNamespace(executable=executable, dll=dll, buffers=buffers)
    finally:
        backend.close_native_warm_pools()
        assert all(b.process.returncode == 0 and not b.path.parent.exists() for b in buffers)
        assert not worker_pool._warm_pools


def test_warm_status_no_result_copy_and_path_sha_abi_isolation(bridge, native_stub):
    path = publish(bridge, "unit.wt", [Point(2, 7), Point(5, 4)])
    twin = bridge.root / "work" / "same.wt"
    twin.write_bytes(path.read_bytes())
    changed = publish(bridge, "changed.wt", [Point(1, 7), Point(6, 4)])
    original = binding(path)
    pool = worker_pool.get_warm_pool(bridge.root, max_workers=4)
    with patch.object(pool, "_copy_result", wraps=pool._copy_result) as results, \
            patch.object(pool, "_copy", wraps=pool._copy) as copies:
        first = backend.native_file_info_warm(bridge.root, **original)
        assert first["mode"] == "warm_pooled_x86" and first["reused_session"] is False
        assert first["native_bounds"] is None and first["native_bounds_verified"] is False
        assert first["reader_bbox"] == [2, 4, 5, 7] and first["record_ids"] == [1, 2]
        assert first["active"] == 2 and first["revision"] == 0 and first["abi_isolated"] is True
        first["reader_bbox"].clear()
        hot = backend.native_file_info_warm(bridge.root, **original)
        assert hot["pid"] == first["pid"] and hot["reused_session"] is True
        assert hot["reader_bbox"] == [2, 4, 5, 7]
        assert native_stub.buffers[0].requests == ["status", "status"]
        results.assert_not_called()
        copies.assert_called_once()
        assert copies.call_args.args[1].name == "input.wt"
        assert not list(pool.work_dir.glob("task-*")) and not list(pool.work_dir.rglob("result.*"))
    other = backend.native_file_info_warm(bridge.root, **binding(twin))
    assert other["sha256"] == hot["sha256"] and other["pid"] != hot["pid"]
    assert not other["reused_session"]
    replace_same_stat(path, changed.read_bytes())
    with pytest.raises(BridgeError, match="STALE_SOURCE"):
        backend.native_file_info_warm(bridge.root, **original)
    fresh = backend.native_file_info_warm(bridge.root, **binding(path))
    assert not fresh["reused_session"] and fresh["pid"] not in {hot["pid"], other["pid"]}
    assert fresh["sha256"] != hot["sha256"] and fresh["reader_bbox"] == [1, 4, 6, 7]
    assert pool.retirements[-1]["reason"] == "source_changed" and pool.retirements[-1]["pid"] == hot["pid"]
    assert set(pool._slots) == {(p.resolve(), digest(p), pool.abi_key) for p in (path, twin)}
    for binary in (native_stub.dll, native_stub.executable):
        previous = worker_pool.get_warm_pool(bridge.root)
        binary.write_bytes(binary.read_bytes() + b" revision")
        with pytest.raises(BridgeError, match="NATIVE_POOL_ABI_CHANGED"):
            previous.inspect_warm(**binding(path))
        new = backend.native_file_info_warm(bridge.root, **binding(path))
        assert new["sha256"] == fresh["sha256"] and new["abi_fingerprint"] != fresh["abi_fingerprint"]
        assert new["pid"] != fresh["pid"] and not new["reused_session"]
        assert previous._closed and not previous._slots
        fresh = new


def test_batch_prewarm_respects_capacity_and_accurate_reuse(bridge, native_stub):
    paths = [publish(bridge, f"batch{i}.wt", [Point(i, i)]) for i in range(3)]
    files = [binding(p) for p in paths]
    pool = worker_pool.get_warm_pool(bridge.root, max_workers=2)
    with pytest.raises(BridgeError, match="NATIVE_POOL_LIMITS"):
        pool.prewarm(files)
    assert native_stub.buffers == []
    with patch.object(pool, "prewarm", wraps=pool.prewarm) as warm:
        result = backend.native_batch_inspect_warm(bridge.root, files, max_workers=2)
        assert [c.args[0] for c in warm.call_args_list] == [files[:2], files[2:]]
    assert result["mode"] == "warm_pooled_x86" and result["count"] == result["reused_count"] == 3
    assert [row["sha256"] for row in result["results"]] == [digest(p) for p in paths]
    assert all(row["reused_session"] for row in result["results"])
    assert [row["pid"] for row in result["results"]] == [b.process.pid for b in native_stub.buffers]
    assert len(pool.started_processes) == 3 and pool.retirements[0]["reason"] == "capacity"
    again = backend.native_batch_inspect_warm(bridge.root, [files[2], files[0]], prewarm=False)
    assert again["reused_count"] == 1 and [r["reused_session"] for r in again["results"]] == [True, False]
    assert again["results"][0]["pid"] == result["results"][2]["pid"]
    with pytest.raises(BridgeError, match="NATIVE_POOL_INPUT"):
        backend.native_batch_inspect_warm(bridge.root, [{"file": str(paths[0])}])


def test_retire_path_immediate_and_on_lease_release(bridge, native_stub):
    path = publish(bridge, "lease.wt", [Point(3, 1)])
    pool = worker_pool.get_warm_pool(bridge.root)
    pool.prewarm([binding(path)])
    assert pool.retire_path(path) == 1 and pool.retire_path(path) == 0
    assert not pool._slots and native_stub.buffers[0].process.returncode == 0
    assert pool.retirements[-1]["reason"] == "invalidated_after_edit"
    key, reader = pool._source(**binding(path))
    with pool._lease(key, reader) as (slot, reused):
        assert not reused and slot.leased
        assert pool.retire_path(path, "modified") == 1 and pool.retire_path(path) == 0
        assert slot.retire_on_release and slot.native.process.poll() is None and slot.path.is_file()
    assert key not in pool._slots and slot.native.process.poll() == 0 and not slot.path.exists()
    assert pool.retirements[-1] == {"pid": slot.pid, "reason": "modified", "tasks": 1, "exit_code": 0}


def test_retire_file_from_warm_pools_matches_resolved_path_across_roots(bridge, native_stub):
    path = publish(bridge, "shared.wt", [Point(1, 0)])
    twin = bridge.root / "work" / "twin.wt"
    twin.write_bytes(path.read_bytes())
    pools = [worker_pool.get_warm_pool(root) for root in (bridge.root, bridge.root / "work" / "other")]
    for pool in pools:
        pool.prewarm([binding(path), binding(twin)])
    assert worker_pool.retire_file_from_warm_pools(path) == 2
    assert worker_pool.retire_file_from_warm_pools(path) == 0
    for pool in pools:
        assert [key[0] for key in pool._slots] == [twin]
        assert pool.retirements[-1]["reason"] == "edited"
        assert pool.inspect_warm(**binding(twin))["reused_session"]


def test_close_native_warm_pools_root_specific_and_global(bridge, native_stub):
    path = publish(bridge, "close.wt", [Point(1, 0)])
    other = bridge.root / "work" / "other"
    one, two = (worker_pool.get_warm_pool(root) for root in (bridge.root, other))
    for pool in (one, two):
        pool.prewarm([binding(path)])
    backend.close_native_warm_pools(bridge.root)
    assert one._closed and not one._slots and not two._closed
    assert two.inspect_warm(**binding(path))["reused_session"]
    with pytest.raises(BridgeError, match="NATIVE_POOL_CLOSED"):
        one.inspect_warm(**binding(path))
    backend.close_native_warm_pools()
    backend.close_native_warm_pools()
    assert two._closed and not two._slots and not worker_pool._warm_pools
    assert [pool.retirements[0]["reason"] for pool in (one, two)] == ["close", "close"]


@pytest.mark.parametrize("leased", [False, True])
def test_native_edit_invalidates_idle_or_leased_slot_and_rechecks_on_exit(bridge, native_stub, leased):
    source = publish(bridge, "edit.wt", [Point(1, 2)])
    moved = publish(bridge, "moved.wt", [Point(3, 4)])
    pool = worker_pool.get_warm_pool(bridge.root)
    prior, = pool.prewarm([binding(source)])
    key, reader = pool._source(**binding(source))
    slot = pool._slots[key]

    def invoke(executable, dll, directory, kind, operation, output=None):
        assert kind == "POINT" and (executable, dll) == (native_stub.executable, native_stub.dll)
        if operation == "point.move":
            assert (directory / "input.wt").read_bytes() == source.read_bytes()
            assert (directory / "updates.txt").read_text(encoding="ascii").split() == ["1", "3.0", "4.0"]
            if leased:
                assert slot.retire_on_release and slot.native.process.poll() is None
            else:
                assert not pool._slots and slot.native.process.poll() == 0
                # A new reader can arrive between invalidation and the final sweep.
                assert pool.inspect_warm(**binding(source))["pid"] != prior["pid"]
            output.write_bytes(moved.read_bytes())
            return {"pid": 11, "active": 1}
        assert operation == "inspect" and (directory / "input.wt").read_bytes() == moved.read_bytes()
        return {"pid": 12, "active": 1}

    with pool._lease(key, reader) if leased else nullcontext(), patch.object(backend, "_invoke", invoke):
        result = backend.prepare_native_operation(
            bridge, "point.move", **binding(source), parameters={"updates": [{"record_id": 1, "x": 3, "y": 4}]},
            request_id="move")
        assert result["state"] == "PREPARED" and result["comparison"]["changed_ids"] == [1]
        assert (key in pool._slots) == leased
    assert not pool._slots
    assert [r["reason"] for r in pool.retirements] == ["native_edit"] * (1 if leased else 2)
    assert digest(Path(bridge.apply("move")["output"])) == digest(moved)
    assert read_snapshot(source).geometries == (Point(1, 2),)


def test_native_info_default_requires_opt_in_and_fresh_isolated_process(bridge, monkeypatch):
    path = publish(bridge, "original.wt", [Point(5, 2)])
    args = binding(path)
    with patch.object(backend, "_run_child", side_effect=AssertionError("must not launch")):
        for inspect in (backend.native_file_info, backend.native_file_info_warm):
            with pytest.raises(BridgeError, match="LEGACY_HOST_DISABLED"):
                inspect(bridge.root, **args)
    launches = []

    def child(argv, folder, log_name):
        launches.append(folder)
        assert folder.parent == bridge.root / "work" and folder.name.startswith("native-read-")
        assert argv[1] == "inspect" and Path(argv[3]) == folder / "input.wt"
        assert Path(argv[3]).read_bytes() == path.read_bytes() and argv[5] == "-"
        return ({"pid": 800 + len(launches), "log": str(folder / log_name)},
                [{"event": "count", "active": 1, "record_upper_bound": 1},
                 {"event": "bounds", "native_bounds": [4, 1, 6, 3]}])

    monkeypatch.setattr(backend, "backend_configuration", lambda root: (root / "stub.exe", root / "stub.dll"))
    monkeypatch.setattr(backend, "NativePathAlias", lambda folder: nullcontext(SimpleNamespace(path=folder)))
    monkeypatch.setattr(backend, "_run_child", child)
    with patch.object(worker_pool, "get_warm_pool", side_effect=AssertionError("unexpected pool lookup")):
        receipts = [backend.native_file_info(bridge.root, **args) for _ in range(2)]
    assert len(set(launches)) == 2 and all(not folder.exists() for folder in launches)
    assert [r["pid"] for r in receipts] == [801, 802]
    assert all(r["mode"] == "isolated_native_x86" and r["native_bounds"] == [4, 1, 6, 3] for r in receipts)
    assert digest(path) == args["expected_sha256"]


def export_qgis(bridge, source):
    folder = bridge.root / "deliverables" / "qgis"
    result = interchange.export_interchange_package(bridge.root, [binding(source)], "qgis_gpkg", folder)
    assert result["verified"] is True and result["target"] == "qgis_gpkg"
    assert Path(result["package_dir"]) == folder and result["feature_count"] == len(read_snapshot(source).ids)
    return folder


@pytest.fixture
def geologic_package(bridge):
    codes = ["Q", "K", "J", "T", "J", "X_UNKNOWN"]
    # The explicit color occurs after an uncolored feature in the same class.
    props = [{"ID": 7, "CODE": code, "RGB": "12,34,56" if i == 4 else ""} for i, code in enumerate(codes)]
    path = publish(bridge, "units.wp", [box(X + 20*i, Y, X + 20*i + 10, Y + 10) for i in range(len(codes))],
                   props=props, modern=True)
    return export_qgis(bridge, path)


def test_qgis_classification_rgba_labels_override_default_and_gpkg_field(geologic_package):
    folder = geologic_package
    renderer = ET.parse(folder / "units.qml").find("./renderer-v2[@type='categorizedSymbol']")
    assert renderer is not None and renderer.get("attr") == "CODE"
    categories = renderer.findall("./categories/category")
    symbols = renderer.findall("./symbols/symbol")
    assert len(categories) == len(symbols) == 6
    assert {c.get("value") for c in categories} == {"Q", "K", "J", "T", "X_UNKNOWN", ""}
    ids = {s.attrib["name"] for s in symbols}
    assert len(ids) == len(symbols) and {c.attrib["symbol"] for c in categories} == ids
    colors = {}
    for symbol in symbols:
        assert symbol.get("type") == "fill"
        color = symbol.find("./layer[@class='SimpleFill']/Option/Option[@name='color']")
        assert color is not None
        colors[symbol.attrib["name"]] = color.attrib["value"]
    assert all(c.get("render") == "true" for c in categories)
    resolved = {c.attrib["value"]: (c.attrib["label"], colors[c.attrib["symbol"]]) for c in categories}
    assert resolved["Q"] == ("Q (第四系)", "255,255,115,255")
    assert resolved["K"] == ("K (白垩系)", "140,255,0,255")
    assert resolved["J"][1] == "12,34,56,255"
    assert resolved["T"] == ("T (三叠系)", "217,128,255,255")
    assert resolved["X_UNKNOWN"] == ("X_UNKNOWN", "64,64,64,255")
    assert resolved[""] == ("其他", "64,64,64,255")
    frame = pyogrio.read_dataframe(folder / "layers.gpkg", layer="units")
    assert frame["CODE"].tolist() == ["Q", "K", "J", "T", "J", "X_UNKNOWN"]
    assert frame["RGB"].iloc[4] == "12,34,56"
    assert frame["_mapgis_record"].tolist() == [1, 2, 3, 4, 5, 6]
    assert frame.crs.to_epsg() == 4528 and frame.geometry.area.tolist() == [100.0] * 6
    assert interchange.verify_interchange_package(folder)["verified"] is True


def test_qgis_verifier_rejects_dangling_symbol_even_with_matching_manifest(geologic_package):
    folder = geologic_package
    qml = folder / "units.qml"
    tree = ET.parse(qml)
    assert tree.find(".//symbol[@name='999']") is None
    tree.find(".//category[@value='K']").set("symbol", "999")
    tree.write(qml, encoding="utf-8", xml_declaration=True)
    with pytest.raises(BridgeError, match="INTERCHANGE_INTEGRITY: output SHA-256"):
        interchange.verify_interchange_package(folder)
    manifest = folder / "interchange-manifest.json"
    document = json.loads(manifest.read_bytes())
    member, = (row for row in document["outputs"] if row["name"] == qml.name)
    member.update(sha256=digest(qml), bytes=qml.stat().st_size)
    manifest.write_bytes(codec.compact_json_bytes(document))
    with pytest.raises(BridgeError, match="INTERCHANGE_READBACK: invalid QML categories or symbol references"):
        interchange.verify_interchange_package(folder)


def test_qgis_id_only_layer_uses_single_symbol(bridge):
    path = publish(bridge, "plain.wt", [Point(X, Y), Point(X + 1, Y + 1)], modern=True)
    assert read_snapshot(path).attr_columns == ("ID",)
    folder = export_qgis(bridge, path)
    renderer = ET.parse(folder / "plain.qml").find("./renderer-v2")
    assert renderer.get("type") == "singleSymbol" and renderer.get("attr") is None
    assert renderer.find("categories") is None
    symbol, = renderer.findall("./symbols/symbol")
    assert symbol.get("type") == "marker" and symbol.find("./layer").get("class") == "SimpleMarker"
    assert interchange.verify_interchange_package(folder)["feature_count"] == 2


def test_columnar_gpkg_real_write_and_read_batches_preserve_every_record(bridge):
    # Cross both production batch sizes, leaving a nonempty short final batch.
    count = 50_003
    codes = ["QKJT"[i % 4] for i in range(count)]
    rocks = [f"岩性{i:05d}" for i in range(count)]
    texts = [f"地层{i:05d}" for i in range(count)]
    props = [{"ID": 99, "CODE": code, "岩性": rock} for code, rock in zip(codes, rocks, strict=True)]
    path = publish(bridge, "samples.wt", (Point(X + i / 4, Y + i % 7) for i in range(count)),
                   props=props, texts=texts, modern=True)
    writes, reads = [], []
    write_frame, read_frame = pyogrio.write_dataframe, pyogrio.read_dataframe

    def write_batch(frame, target, **options):
        writes.append((len(frame), options.get("append", False), frame["_mapgis_record"].iloc[0]))
        return write_frame(frame, target, **options)

    def read_batch(source, **options):
        reads.append((options.get("skip_features"), options.get("max_features"), options.get("columns")))
        return read_frame(source, **options)

    def reject_row_view(layer):
        pytest.fail("columnar GeoPackage export materialized the legacy row view")

    with patch.object(interchange._Layer, "records", property(reject_row_view)), \
            patch.object(pyogrio, "write_dataframe", write_batch), \
            patch.object(pyogrio, "read_dataframe", read_batch):
        folder = export_qgis(bridge, path)
        assert writes == [(50_000, False, 1), (3, True, 50_001)]
        expected_reads = [(0, 20_000, []), (20_000, 20_000, []), (40_000, 10_003, [])]
        assert reads == expected_reads
        reads.clear()
        checked = interchange.verify_interchange_package(folder)
        assert reads == expected_reads
    assert checked["layers"]["samples"] == {
        "bounds": [X, Y, X + (count - 1) / 4, Y + 6], "feature_count": count}
    gpkg = folder / "layers.gpkg"
    with closing(sqlite3.connect(gpkg)) as db:
        assert db.execute("SELECT srs_id FROM gpkg_geometry_columns WHERE table_name='samples'").fetchone() == (4528,)
        assert db.execute('SELECT COUNT(*), COUNT(DISTINCT "_mapgis_record") FROM samples').fetchone() == (count, count)
    frame = pyogrio.read_dataframe(gpkg, layer="samples")
    assert frame.crs.to_epsg() == 4528 and frame.crs.equals(CRS.from_epsg(4528), ignore_axis_order=True)
    assert frame["CODE"].tolist() == codes and frame["岩性"].tolist() == rocks
    assert frame["_mapgis_label"].tolist() == texts and frame["ID"].tolist() == [99] * count
    assert frame["_mapgis_record"].tolist() == list(range(1, count + 1))
    assert frame.geometry.x.tolist() == [X + i / 4 for i in range(count)]
    assert frame.geometry.y.tolist() == [Y + i % 7 for i in range(count)]
