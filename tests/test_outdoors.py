import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from fastapi.testclient import TestClient
from shapely import LineString, Point

from totally_normal_maps.api import Settings, create_app
from totally_normal_maps.outdoors import build
from .api_fixture import make_release


class OutdoorTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        base = Path(temp.name)
        _, self.dataset, self.pin = make_release(temp.name)
        db = sqlite3.connect(base / "source")
        db.executescript("""
            CREATE TABLE sources(region,stamp,sha256,skipped);
            CREATE TABLE objects(id INTEGER PRIMARY KEY,kind,name,geom,tags,hiking_route);
            CREATE VIRTUAL TABLE bounds USING rtree(id,west,east,south,north);
        """)
        db.execute("INSERT INTO sources VALUES ('canada','2026-01-01T00:00:00Z',?,0)", ("a"*64,))
        for key, kind, shape in [(42, "cycleway", LineString([(-75.8, 45.42), (-75.52, 45.42)])),
                                 (-42, "beach", Point(-75.71, 45.42))]:
            db.execute("INSERT INTO objects VALUES (?,?,?,?,'{}',NULL)", (key, kind, "Rivière", shape.wkb))
            w, s, e, n = shape.bounds
            db.execute("INSERT INTO bounds VALUES (?,?,?,?,?)", (key, w, e, s, n))
        db.commit()
        db.close()
        self.version = build(base / "source", base / "out")
        self.root = base / "out" / self.version
        self.url = "/outdoors/ca/" + self.version
        self.assertEqual(build(base / "source", base / "again"), self.version)

    def client(self):
        settings = Settings(self.dataset, self.pin, mode="production", tokens={"test": "x"*38},
                            outdoor_release=self.root, outdoor_sha256=self.version)
        return TestClient(create_app(settings), base_url="http://localhost")

    def test_public_immutable_clipped_tiles_and_private_candidates(self):
        with self.client() as client:
            self.assertEqual(client.get("/v1/areas").status_code, 401)
            self.assertEqual(client.get("/outdoors/ca/current.json").json()["version"], self.version)
            manifest = client.get(self.url + "/manifest.json")
            self.assertEqual(hashlib.sha256(manifest.content).hexdigest(), self.version)
            self.assertEqual(manifest.json()["candidates"], 1)
            self.assertEqual(json.loads((self.root / "candidates.ndjson").read_bytes())["source_id"], "node/42")
            self.assertEqual(client.get(self.url + "/candidates.ndjson").status_code, 404)
            index = client.get(self.url + "/index.json").json()
            self.assertGreaterEqual(len(index), 3)
            for x, y, bikes, trails, digest in index:
                self.assertEqual((bikes, trails), (1, 0))
                path = f"{self.url}/tiles/12/{x}/{y}.geojson"
                result = client.get(path, headers={"Accept-Encoding": "gzip"})
                self.assertIn("immutable", result.headers["cache-control"])
                self.assertEqual(result.headers["content-encoding"], "gzip")
                self.assertEqual(hashlib.sha256(result.content).hexdigest(), digest)
                line, = result.json()["features"]
                self.assertEqual(line["id"], "way/42")
                for lon, lat in line["geometry"]["coordinates"]:
                    self.assertLessEqual(abs(lon - ((x+.5)*360/4096-180)), 180/4096)
                request = {"Accept-Encoding": "identity"}
                self.assertEqual(client.get(path, headers=request).content, result.content)
                self.assertEqual(client.head(path, headers=request).headers["etag"], f'"{digest}"')
                request["If-None-Match"] = f'"{digest}"'
                self.assertEqual(client.get(path, headers=request).status_code, 304)
            self.assertEqual(client.get(self.url + "/tiles/12/0/0.geojson").status_code, 404)
            self.assertEqual(client.get(self.url + "/index.json?x=1").status_code, 422)
            self.assertEqual(client.get("/outdoors/ca/old/index.json").status_code, 404)

    def test_changed_file_after_startup_cannot_be_cached(self):
        with self.client() as client:
            x, y, *_ = client.get(self.url + "/index.json").json()[0]
            (self.root / f"tiles/12/{x}/{y}.geojson.gz").write_bytes(b"invalid")
            with self.assertLogs("totally_normal_maps.outdoor_display", "ERROR"):
                response = client.get(self.url + f"/tiles/12/{x}/{y}.geojson")
            self.assertEqual(response.status_code, 503)
            self.assertEqual(response.headers["cache-control"], "no-store")

    def test_tampering_isolated_from_reference_api(self):
        (self.root / "index.json").write_text("[]")
        with self.assertLogs("totally_normal_maps.outdoor_display", "ERROR"), self.client() as client:
            self.assertEqual(client.get(self.url + "/index.json").status_code, 503)
            self.assertEqual(client.get("/readyz").status_code, 200)


class ExtractTests(unittest.TestCase):
    def test_explicit_download_pins_before_publishing_source(self):
        from io import BytesIO
        from unittest.mock import patch
        from totally_normal_maps.outdoors import download_canada
        from totally_normal_maps.catalogue import CatalogueError
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "canada.osm.pbf"
            with patch("totally_normal_maps.__main__.urlopen", return_value=BytesIO(b"bad")):
                with self.assertRaises(CatalogueError):
                    download_canada(path, "0"*64)
            self.assertFalse(path.exists())
            with patch("totally_normal_maps.__main__.urlopen", return_value=BytesIO(b"good")):
                download_canada(path, hashlib.sha256(b"good").hexdigest())
            self.assertEqual(path.read_bytes(), b"good")

    def test_pinned_pbf_to_display(self):
        try:
            import osmium
        except ImportError:
            self.skipTest("optional outdoors extra")
        from totally_normal_maps.outdoor_osm import prepare
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder)
            source = base / "fixture.osm.pbf"
            header = osmium.io.Header()
            header.set("osmosis_replication_timestamp", "2026-01-01T00:00:00Z")
            with osmium.SimpleWriter(str(source), header=header) as writer:
                writer.add_node(osmium.osm.mutable.Node(id=1, location=(-75.72, 45.42),
                                tags={"natural": "beach", "name": "Plage"}))
                writer.add_node(osmium.osm.mutable.Node(id=2, location=(-75.71, 45.42)))
                for key, tags in enumerate([{"highway": "cycleway"}, {"highway": "path"},
                                            {"highway": "cycleway", "access": "private"}], 1):
                    writer.add_way(osmium.osm.mutable.Way(id=key, nodes=[1, 2], tags=tags))
                writer.add_relation(osmium.osm.mutable.Relation(id=9, members=[("w", 2, "")],
                                    tags={"type": "route", "route": "hiking"}))
            with self.assertRaises(ValueError):
                prepare(source, "0"*64, base / "db")
            prepare(source, hashlib.sha256(source.read_bytes()).hexdigest(), base / "db")
            version = build(base / "db", base / "out")
            data = json.loads((base / "out" / version / "manifest.json").read_bytes())
            self.assertEqual(data["counts"], {"beach": 1, "cycleway": 1, "hiking": 1})
