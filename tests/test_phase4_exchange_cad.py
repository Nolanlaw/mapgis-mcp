"""Cluster I regression tests with real native files and independent OGR / DXF readers."""

import json
import sqlite3
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Event
from time import perf_counter

import ezdxf
import geopandas as gpd
import numpy as np
import pyogrio
import pytest
import shapely
from pyproj import CRS
from shapely.geometry import LineString, Point, box, mapping

from mapgis_agent import exchange, interchange
from mapgis_agent.cad_exchange import (
    dxf_source_info,
    prepare_dxf_export,
    prepare_dxf_import,
)
from mapgis_agent.core import Bridge
from mapgis_agent.creation import prepare_creation, prepare_modern_crs_creation
from mapgis_agent.exchange_io import ingest
from mapgis_agent.exchange_io.export import _verify_export
from mapgis_agent.foundation import CACHE_MANAGER, BridgeError, file_sha256
from mapgis_agent.io.crs_sidecar import sidecar_path
from mapgis_agent.snapshot import read_snapshot

TM = {
    "definition": "+proj=tmerc +lat_0=0 +lon_0=117 +k=1 +x_0=500000 +y_0=0 +datum=WGS84 +units=m +no_defs",
    "axis_order": "xy",
}
ZONE = {"definition": "EPSG:4528", "axis_order": "xy"}


def _create(bridge, name, features, crs=ZONE, *, modern=True, scale=50_000):
    template = {"name": name, "map_scale": scale, "crs": crs}
    request = "source-" + name.replace(".", "-")
    create = prepare_modern_crs_creation if modern else prepare_creation
    create(bridge, {"type": "FeatureCollection", "features": features}, template, request)
    return Path(bridge.apply(request)["output"])


def _binding(path):
    return {"file": str(path), "expected_sha256": file_sha256(path)}


def _points(bridge, n):
    # Phase 3 Track 3 grid, identical three numeric attributes and scale.
    features = [
        {
            "type": "Feature",
            "id": str(i + 1),
            "geometry": {
                "type": "Point",
                "coordinates": (500000.25 + i % 1000 * 4, 2800000.5 + i // 1000 * 4),
            },
            "properties": {"ID": i + 1, "GRADE": i % 97, "VALUE": (i % 1001 - 500) / 8.0},
        }
        for i in range(n)
    ]
    return _create(bridge, f"g{n}.wt", features, TM, modern=False, scale=1000)


def test_cold_100k_gpkg_export(tmp_path):
    n = 100_000
    source = _points(Bridge(tmp_path), n)
    bound = _binding(source)
    CACHE_MANAGER.clear_all()
    start = perf_counter()
    result = exchange.export_vector(**bound, output_directory=str(tmp_path / "work/gpkg"), driver="GPKG")
    elapsed = perf_counter() - start
    print(f"100k WT cold GPKG export {elapsed:.6f} s")
    assert result["feature_count"] == n
    frame = pyogrio.read_dataframe(result["exported_file"])
    snap = read_snapshot(source, cache=False)
    assert len(frame) == len(snap.ids) == n
    assert frame.crs.equals(snap.effective_crs)
    assert shapely.equals_exact(frame.geometry.to_numpy(), snap.geom_array, 0).all()
    for field in snap.attr_columns:
        np.testing.assert_array_equal(
            frame[field].to_numpy(), snap.readonly_reader_facade().data[field].to_numpy()
        )
    manifest = json.loads(Path(result["manifest_file"]).read_bytes())
    assert manifest["file_hashes"][Path(result["exported_file"]).name] == file_sha256(result["exported_file"])
    np.testing.assert_array_equal(frame[manifest["physical_id_column"]], snap.ids)
    assert len(manifest["features"]) == n
    for i, (record, rid) in enumerate(zip(manifest["features"], snap.ids, strict=True)):
        style = {k: v for k, v in snap.inspect_style(i).items() if type(v) in (float, int)}
        assert record == {
            "physical_record_id": rid,
            "attribute_ID": i + 1,
            "style": style,
            "text": None,
            "original_attributes": {"ID": i + 1, "GRADE": i % 97, "VALUE": (i % 1001 - 500) / 8.0},
        }
    assert elapsed <= 30


@pytest.mark.parametrize("driver", ["SHP", "GPKG"])
@pytest.mark.parametrize(
    "name,geometry",
    [
        ("sample.wt", Point(40500000, 3450000)),
        ("fault.wl", LineString([(40500000, 3450000), (40500100, 3450100)])),
        ("unit.wp", box(40500000, 3450000, 40500100, 3450100)),
    ],
)
def test_modern_crs_export(tmp_path, driver, name, geometry):
    feature = {"type": "Feature", "id": "f", "geometry": mapping(geometry), "properties": {"ID": 17}}
    source = _create(Bridge(tmp_path), name, [feature])
    assert sidecar_path(source).exists()
    result = exchange.export_vector(
        **_binding(source), output_directory=str(tmp_path / "work/out"), driver=driver
    )
    path = Path(result["exported_file"])
    expected = CRS.from_epsg(4528)
    frame = pyogrio.read_dataframe(path)
    assert frame.crs.to_epsg() == 4528
    assert frame.geometry.item().equals(geometry)
    assert CRS.from_wkt(json.loads(Path(result["manifest_file"]).read_bytes())["crs"]).equals(expected)
    if driver == "SHP":
        prj = path.with_suffix(".prj")
        assert prj.name in result["file_hashes"]
        assert CRS.from_wkt(prj.read_text()).equals(expected, ignore_axis_order=True)
    else:
        with closing(sqlite3.connect(path)) as db:
            assert db.execute("SELECT srs_id FROM gpkg_geometry_columns").fetchall() == [(4528,)]


def _label(bridge, *, modern):
    text = {
        "type": "Feature",
        "id": "note",
        "properties": {"ID": 3},
        "geometry": mapping(Point(40500100 if modern else 500100, 3450005)),
        "text": "煤层",
        "style": {"height": 2.5, "width": 2.5, "angle": 35, "color": 7},
    }
    return _create(bridge, "labels.wt", [text], ZONE if modern else TM, modern=modern)


@pytest.mark.parametrize("modern", [False, True])
def test_dxf_text_units_both_routes(tmp_path, modern):
    bridge = Bridge(tmp_path)
    files = [_binding(_label(bridge, modern=modern))]
    params = {"name": "labels.dxf", "units": "metre", "crs": ZONE if modern else TM}
    prepare_dxf_export(bridge, files, params, "export")
    direct = Path(bridge.apply("export")["output"])
    folder = tmp_path / "work/cad"
    interchange.export_interchange_package(tmp_path, files, "coreldraw", folder)
    for path in [direct, folder / "mapgis.dxf"]:
        doc = ezdxf.readfile(path)
        assert doc.units == 6
        (label,) = doc.modelspace().query("TEXT")
        assert label.dxf.text == "煤层"
        assert label.dxf.height == 125.0
        assert label.dxf.rotation == 35.0
    direct_meta = json.loads(direct.with_suffix(".dxf.json").read_bytes())["native_snapshots"][0]
    handoff_meta = json.loads((folder / "layer-styles.json").read_bytes())["labels"]
    for meta in direct_meta, handoff_meta:
        assert meta["text_height_unit"] == "metre"
        assert meta["text_height_basis"] == "paper_mm"
        assert meta["map_scale"] == 50000
    svg = ET.parse(folder / "preview.svg").find(".//{*}text")
    assert svg.text == "煤层" and float(svg.get("font-size")) == 125
    assert svg.get("transform") == f"rotate(-35 {svg.get('x')} {svg.get('y')})"
    info = dxf_source_info(direct)
    prepare_dxf_import(
        bridge,
        str(direct),
        file_sha256(direct),
        info["members"],
        {"source_units": "metre", "kind": "point", "layers": ["labels"]},
        {"name": "restored.wt", "map_scale": 50000, "crs": params["crs"]},
        "restore",
    )
    restored = read_snapshot(bridge.apply("restore")["output"])
    assert restored.blob_sha256 == files[0]["expected_sha256"]
    assert restored.effective_crs.equals(CRS.from_user_input(params["crs"]["definition"]))
    assert restored.row_style(0)["height"] == 2.5


def test_missing_crs_is_unknown(tmp_path):
    source = _label(Bridge(tmp_path), modern=True)
    orphan = tmp_path / "work/orphan.wt"
    orphan.write_bytes(source.read_bytes())
    with pytest.raises(BridgeError, match="INTERCHANGE_CRS"):
        interchange.export_interchange_package(tmp_path, [_binding(orphan)], "qgis_gpkg", "work/unknown")
    result = exchange.export_vector(
        **_binding(orphan), output_directory=str(tmp_path / "work/raw"), driver="GPKG"
    )
    assert json.loads(Path(result["manifest_file"]).read_bytes())["crs"] is None
    assert pyogrio.read_info(result["exported_file"])["crs"] is None
    shp = exchange.export_vector(
        **_binding(orphan), output_directory=str(tmp_path / "work/shp"), driver="SHP"
    )
    assert not Path(shp["exported_file"]).with_suffix(".prj").exists()
    assert pyogrio.read_info(shp["exported_file"])["crs"] is None


@pytest.mark.parametrize("epsg,xy", [(4549, (511906.779, 3458698.965)), (4490, (120.125, 31.25))])
def test_non_prefixed_and_geographic_crs_keep_xy(tmp_path, epsg, xy):
    bridge = Bridge(tmp_path)
    point = {"type": "Feature", "id": "f", "geometry": mapping(Point(xy)), "properties": {"ID": 1}}
    source = _create(bridge, "zone.wt", [point], {"definition": f"EPSG:{epsg}", "axis_order": "xy"})
    for driver in ("SHP", "GPKG", "GeoJSON"):
        result = exchange.export_vector(
            **_binding(source), output_directory=tmp_path / "work" / driver, driver=driver
        )
        output = Path(result["exported_file"])
        frame = pyogrio.read_dataframe(output)
        assert frame.crs.to_epsg() == epsg
        assert frame.geometry.item().coords[0] == xy
        if driver == "SHP":
            assert CRS.from_wkt(output.with_suffix(".prj").read_text()).equals(
                CRS.from_epsg(epsg), ignore_axis_order=True
            )


def test_prepared_export_guards_crs_companion(tmp_path):
    bridge = Bridge(tmp_path)
    source = _label(bridge, modern=True)
    receipt = exchange.prepare_export(bridge, **_binding(source), driver="SHP", request_id="pending")
    companion = sidecar_path(source)
    companion.write_bytes(companion.read_bytes() + b"\n")
    with pytest.raises(BridgeError, match="STALE_SOURCE"):
        bridge.apply("pending")
    assert not Path(receipt["output"]).exists()


@pytest.mark.parametrize(
    "column,error",
    [
        ("identity", "READBACK_ATTRIBUTE_LOSS"),
        ("grade", "READBACK_ATTRIBUTE_LOSS"),
        ("geometry", "geometry mismatch at index 2"),
        ("crs", "READBACK_CRS_LOSS"),
    ],
)
def test_export_verification_rejects_saved_corruption(tmp_path, column, error):
    frame = gpd.GeoDataFrame(
        {"identity": [1, 2, 3], "grade": [1.0, 2.0, 3.0]},
        geometry=[Point(1, 2), Point(3, 4), Point(5, 6)],
        crs="EPSG:4549",
    )
    output = tmp_path / "readback.gpkg"
    changed = frame.copy()
    if column == "crs":
        changed = changed.set_crs("EPSG:4528", allow_override=True)
    else:
        changed.at[2, column] = Point(8, 9) if column == "geometry" else 4
    pyogrio.write_dataframe(changed, output)
    with pytest.raises(BridgeError, match=error):
        _verify_export(output, frame, ["identity", "grade"])


def test_reordered_5000_sidecar_linear_lookup(tmp_path, monkeypatch):
    n = 5000
    bridge = Bridge(tmp_path)
    source = _points(bridge, n)
    result = exchange.export_vector(
        **_binding(source), output_directory=str(tmp_path / "work/query"), driver="GPKG"
    )
    path = Path(result["exported_file"])
    side = Path(result["manifest_file"])
    doc = json.loads(side.read_bytes())
    doc["features"].reverse()
    side.write_text(json.dumps(doc), encoding="utf8")
    match = ingest._match_sidecar
    timings = []

    class CountVisits(list):
        visits = 0

        def __iter__(self):
            for entry in super().__iter__():
                self.visits += 1
                yield entry

    def measured(features, slots):
        entries = CountVisits(features)
        start = perf_counter()
        ordered = match(entries, slots)
        timings.append(perf_counter() - start)
        assert entries.visits == n
        assert [f["physical_record_id"] for f in ordered] == slots
        return ordered

    monkeypatch.setattr(ingest, "_match_sidecar", measured)
    exchange.prepare_import(
        bridge, str(path), file_sha256(path), {"name": "again.wt", "map_scale": 1000, "crs": TM}, "import"
    )
    restored = read_snapshot(bridge.apply("import")["output"])
    assert restored.attr_columns_data == read_snapshot(source).attr_columns_data
    (elapsed,) = timings
    print(f"5000 reversed sidecar entries {elapsed * 1000:.6f} ms")
    assert elapsed < 0.05
    with pytest.raises(BridgeError, match="SIDECAR_IDENTITIES_DIFFER"):
        match(doc["features"], [1] * n)


def test_query_index_singleflight_independent_keys_and_global_budget(tmp_path, monkeypatch):
    bridge = Bridge(tmp_path)
    left = _binding(_label(bridge, modern=True))
    right = _binding(_points(bridge, 3))
    build = exchange._build_query_index
    started, release = Event(), Event()
    calls = []

    def paused(snapshot):
        calls.append(snapshot.blob_sha256)
        if snapshot.blob_sha256 == left["expected_sha256"]:
            started.set()
            assert release.wait(10)
        return build(snapshot)

    def query(source):
        return exchange.query_attributes(**source, sql="SELECT COUNT(*) FROM features")["rows"]

    monkeypatch.setattr(exchange, "_build_query_index", paused)
    exchange.clear_attribute_query_cache()
    assert CACHE_MANAGER.stats()["caches"]["attribute_query"]["entries"] == 0
    with ThreadPoolExecutor(max_workers=3) as executor:
        first = executor.submit(query, left)
        try:
            assert started.wait(5)
            duplicate = executor.submit(query, left)
            other = executor.submit(query, right)
            # This must complete while the first build is still paused.
            assert other.result(timeout=5) == [[3]]
            assert not first.done()
        finally:
            release.set()
        assert first.result(timeout=5) == duplicate.result(timeout=5) == [[1]]
    assert calls == [left["expected_sha256"], right["expected_sha256"]]
    stats = CACHE_MANAGER.stats()["caches"]["attribute_query"]
    assert stats["entries"] == 2 and stats["bytes"] > 0
    old_budget = CACHE_MANAGER.global_limit_bytes
    try:
        CACHE_MANAGER.enforce_global_budget(0)
        assert CACHE_MANAGER.stats()["caches"]["attribute_query"]["entries"] == 0
        assert query(left) == [[1]]
        assert CACHE_MANAGER.stats()["caches"]["attribute_query"]["bytes"] == 0
    finally:
        CACHE_MANAGER.enforce_global_budget(old_budget)


def test_clear_during_query_build_fences_publication(tmp_path, monkeypatch):
    binding = _binding(_label(Bridge(tmp_path), modern=True))
    build = exchange._build_query_index
    started, release = Event(), Event()

    def pause_after_build(snapshot):
        entry = build(snapshot)
        started.set()
        assert release.wait(10)
        return entry

    CACHE_MANAGER.clear_all()
    monkeypatch.setattr(exchange, "_build_query_index", pause_after_build)
    with ThreadPoolExecutor(max_workers=1) as pool:
        result = pool.submit(exchange.query_attributes, **binding, sql="SELECT ID FROM features")
        try:
            assert started.wait(5)
            CACHE_MANAGER.clear_all()
        finally:
            release.set()
        assert result.result(timeout=5)["rows"] == [[3]]
    assert CACHE_MANAGER.stats()["caches"]["attribute_query"]["entries"] == 0


def test_qml_distinguishes_two_explicit_colors_for_the_same_code(tmp_path):
    colors = ["140,255,0", "10,20,30", "10,20,30"]
    features = [
        {
            "type": "Feature",
            "id": str(i),
            "geometry": mapping(box(40500000 + 10 * i, 3450000, 40500008 + 10 * i, 3450008)),
            "properties": {"ID": 7, "CODE": "K", "RGB": rgb},
        }
        for i, rgb in enumerate(colors)
    ]
    path = _create(Bridge(tmp_path), "units.wp", features)
    folder = tmp_path / "work/qgis"
    interchange.export_interchange_package(tmp_path, [_binding(path)], "qgis_gpkg", folder)
    renderer = ET.parse(folder / "units.qml").find("renderer-v2")
    frame = pyogrio.read_dataframe(folder / "layers.gpkg")
    symbols = {
        s.get("name"): s.find(".//Option[@name='color']").get("value")
        for s in renderer.findall("./symbols/symbol")
    }
    classes = {c.get("value"): symbols[c.get("symbol")] for c in renderer.findall("./categories/category")}
    assert frame["CODE"].tolist() == ["K"] * 3
    assert [classes[k] for k in frame[renderer.get("attr")]] == [c + ",255" for c in colors]


def test_detached_modern_scale_is_not_inferred_from_extent(tmp_path):
    bridge = Bridge(tmp_path)
    original = _label(bridge, modern=True)
    path = tmp_path / "work" / original.name
    path.write_bytes(original.read_bytes())
    sidecar_path(path).write_bytes(sidecar_path(original).read_bytes())
    files = [_binding(path)]
    prepare_dxf_export(bridge, files, {"name": "unit.dxf", "units": "metre", "crs": ZONE}, "detached")
    direct = Path(bridge.apply("detached")["output"])
    folder = tmp_path / "work/detached"
    interchange.export_interchange_package(tmp_path, files, "coreldraw", folder)
    direct_meta = json.loads(direct.with_suffix(".dxf.json").read_bytes())["native_snapshots"][0]
    handoff_meta = json.loads((folder / "layer-styles.json").read_bytes())["labels"]
    for file, metadata in [(direct, direct_meta), (folder / "mapgis.dxf", handoff_meta)]:
        (text,) = ezdxf.readfile(file).modelspace().query("TEXT")
        assert text.dxf.height == 2.5
        assert metadata["map_scale"] is None
        assert metadata["text_height_unit"] == "metre"
        assert metadata["text_height_basis"] == "source_model_units"
