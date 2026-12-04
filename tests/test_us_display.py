"""Offline US display build, release integrity and protected HTTP reads."""
from contextlib import closing
import gzip
import hashlib
import json
from pathlib import Path
import secrets
import shutil
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
import shapely

from tests.test_us_pilot import fixture
from totally_normal_maps.api import Settings
from totally_normal_maps.catalogue import read_json, sha256, write_json
from us_maps import display, pilot
from us_maps.api import create_app


class DisplayTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        shell = shapely.box(-77.9, 37.7, -77.7, 37.9).difference(shapely.box(-77.85, 37.75, -77.8, 37.8))
        shape = shapely.MultiPolygon([shell, shapely.box(-77.95, 37.4, -77.9, 37.45)])
        lock = fixture(self.root, third_place=shape)
        self.enterContext(patch.object(pilot, "SOURCE_LOCK", lock))
        self.ids = ("us-place-5100001", "us-place-5100003")
        self.enterContext(patch.object(display, "MEMBERS", self.ids))
        self.base = self.root / "base"
        self.pin = pilot.build(self.root, self.base)
        self.out = self.root / "prepared"
        self.version = pilot.prepare_display(self.base, self.out, self.pin)

    def client(self, directory=None, version=None, *, root_path=""):
        token = secrets.token_urlsafe(32)
        settings = Settings(dataset=directory or self.out, manifest_sha256=version or self.version,
                            tokens={"test": token}, allowed_hosts=("testserver",))
        c = self.enterContext(TestClient(create_app(settings, root_path=root_path)))
        c.headers.update({"Authorization": "Bearer " + token, "If-Match": '"' + (version or self.version) + '"'})
        return c

    def test_focus_and_byte_identity_across_releases(self):
        self.assertNotEqual(self.pin, self.version)
        self.assertEqual(pilot.prepare_display(self.base, self.root / "repeat", self.pin), self.version)
        self.assertEqual((self.base / "catalogue.sqlite3").read_bytes(), (self.out / "catalogue.sqlite3").read_bytes())
        changed = self.root / "renamed"
        shutil.copytree(self.base, changed)
        with closing(sqlite3.connect(changed / "catalogue.sqlite3")) as db, db:
            db.execute("UPDATE areas SET name='Updated name' WHERE id=?", (self.ids[0],))
        pin = pilot.seal(changed, pilot.RELEASE_FORMAT, pilot.FILES)
        revised = self.root / "revised"
        version = pilot.prepare_display(changed, revised, pin)
        self.assertNotEqual(version, self.version)
        for name in (display.IDENTITY, display.GZIP):
            self.assertEqual((self.out / name).read_bytes(), (revised / name).read_bytes())
        uri = "/v1/areas/" + self.ids[0] + "/display-package"
        first, second = self.client().get(uri), self.client(revised, version).get(uri)
        self.assertNotEqual(first.headers["ETag"], second.headers["ETag"])
        self.assertEqual(first.json()["geometry"], second.json()["geometry"])

    def test_protected_descriptors_and_precompressed_artifact(self):
        with patch.object(display, "display_shapes", side_effect=AssertionError("runtime simplification")):
            c = self.client()
            summary = c.get("/v1/datasets/current/summary").json()
            self.assertEqual(summary["display_group"]["place_ids"], list(self.ids))
            specs, boxes = [], []
            for uid in self.ids:
                path = "/v1/areas/" + uid + "/display-package?layer=census"
                r = c.get(path)
                self.assertEqual(r.status_code, 200)
                doc = r.json()
                self.assertEqual(doc["requested_area_id"], uid)
                self.assertEqual(doc["dataset_version"], self.version)
                specs.append(doc["geometry"])
                boxes.append(doc["viewport_bbox"])
                self.assertEqual(c.head(path).headers["Content-Length"], str(len(r.content)))
                self.assertEqual(c.get(path, headers={"If-None-Match": r.headers["ETag"]}).status_code, 304)
            self.assertEqual(specs[0], specs[1])
            self.assertNotEqual(*boxes)
            g = specs[0]
            self.assertEqual(sha256(self.out / display.IDENTITY), g["sha256"])
            features = json.loads((self.out / display.IDENTITY).read_bytes())["features"]
            self.assertEqual([f["bbox"] for f in features], boxes)
            self.assertEqual([f["id"] for f in features], list(self.ids))
            self.assertEqual(display.ring_counts(shapely.geometry.shape(features[1]["geometry"])), [0, 1])
            for encoding, name in (("identity", display.IDENTITY), ("gzip", display.GZIP)):
                h = {"Accept-Encoding": encoding}
                with c.stream("GET", g["path"], headers=h) as r:
                    wire = b"".join(r.iter_raw())
                    self.assertEqual(wire, (self.out / name).read_bytes())
                    self.assertEqual(r.headers["ETag"], '"' + hashlib.sha256(wire).hexdigest() + '"')
                    self.assertIn("private", r.headers["Cache-Control"])
                    self.assertIn("Accept-Encoding", r.headers["Vary"])
                    self.assertEqual(hashlib.sha256(gzip.decompress(wire) if encoding == "gzip" else wire).hexdigest(), g["sha256"])
                self.assertEqual(c.head(g["path"], headers=h).headers["Content-Length"], str(len(wire)))
                h["If-None-Match"] = r.headers["ETag"]
                self.assertEqual(c.get(g["path"], headers=h).status_code, 304)
                self.assertEqual(c.get(g["path"], headers={**h, "If-Match": '"old"'}).status_code, 412)
            self.assertEqual(c.get(g["path"], headers={"Range": "bytes=0-1"}).status_code, 422)
            del c.headers["Authorization"]
            for path in (path, g["path"]):
                self.assertEqual(c.get(path, headers={"If-None-Match": "*"}).status_code, 401)

    def test_shared_host_links_and_access(self):
        direct = self.client()
        mounted = self.client(root_path="/us")
        path = f"/v1/areas/{self.ids[0]}/display-package"
        original = direct.get(path)
        response = mounted.get("/us" + path)
        self.assertEqual(response.status_code, 200)
        geometry = response.json()["geometry"]
        original_geometry = original.json()["geometry"]
        self.assertEqual(geometry, {**original_geometry, "path": "/us" + original_geometry["path"]})
        self.assertNotEqual(response.headers["ETag"], original.headers["ETag"])
        self.assertEqual(mounted.head("/us" + path).headers["ETag"], response.headers["ETag"])
        self.assertEqual(mounted.get("/us" + path, headers={"If-None-Match": original.headers["ETag"]}).status_code, 200)
        self.assertEqual(mounted.get("/us" + path, headers={"If-None-Match": response.headers["ETag"]}).status_code, 304)
        artifact = mounted.get(geometry["path"], headers={"Accept-Encoding": "gzip"})
        self.assertEqual(artifact.content, (self.out / display.IDENTITY).read_bytes())
        self.assertEqual(artifact.headers["X-Maps-Dataset-Version"], self.version)
        self.assertEqual(mounted.get(geometry["path"], headers={"If-Match": '"old"'}).status_code, 412)

        self.assertEqual(mounted.get("/us/readyz").json()["country"], "US")
        self.assertIn("/us/openapi.json", mounted.get("/us/docs").text)
        schema = mounted.get("/us/openapi.json").json()
        self.assertIn({"url": "/us"}, schema["servers"])
        self.assertIn("/v1/lookup", schema["paths"])
        self.assertEqual(mounted.get("/us/docs/", follow_redirects=False).status_code, 404)

        del mounted.headers["Authorization"]
        for url in ("/us" + path, geometry["path"], "/us/v1/datasets/current/summary"):
            with self.subTest(url=url):
                self.assertEqual(mounted.get(url, headers={"If-None-Match": "*"}).status_code, 401)
                self.assertEqual(mounted.get(url, headers={"Authorization": direct.headers["Authorization"]}).status_code, 401)

    def test_invalid_public_mount(self):
        with self.assertRaisesRegex(ValueError, "root path"):
            self.client(root_path="//other.example")

    def test_scope_and_lookup_only_release(self):
        c = self.client()
        for uid, status in (("us-place-5100002", 409), ("us-state-51", 422), ("unknown", 404)):
            self.assertEqual(c.get("/v1/areas/" + uid + "/display-package").status_code, status)
        path = "/v1/areas/" + self.ids[0] + "/display-package"
        for query in ("?layer=administrative", "?format=csv", "?layer=census&layer=census"):
            self.assertEqual(c.get(path + query).status_code, 422)
        self.assertEqual(c.get("/v1/display-packages/" + "0" * 64 + ".geojson").status_code, 404)
        old = self.client(self.base, self.pin)
        self.assertNotIn("display_group", old.get("/v1/datasets/current/summary").json())
        self.assertEqual(old.get(path).status_code, 409)
        self.assertEqual(old.post("/v1/lookup", json={"longitude": -77.2, "latitude": 37.4}).status_code, 200)

    def test_failed_prepare_and_integrity(self):
        with self.assertRaisesRegex(ValueError, "pin"):
            pilot.prepare_display(self.base, self.root / "invalid", self.version)
        with patch.object(display, "CBSA", "99999"), self.assertRaisesRegex(ValueError, "metro membership"):
            pilot.prepare_display(self.base, self.root / "invalid", self.pin)
        self.assertFalse((self.root / "invalid").exists())
        c = self.client()
        g = read_json(self.out / display.BASE)["geometry"]
        (self.out / display.GZIP).write_bytes(b"broken")
        self.assertEqual(c.get(g["path"], headers={"Accept-Encoding": "gzip", "If-None-Match": "*"}).status_code, 503)
        with self.assertRaisesRegex(ValueError, "integrity"):
            pilot.verify(self.out, self.version)
        # A newly sealed manifest must still agree with the decoded representation.
        manifest = read_json(self.out / "manifest.json")
        manifest["files"][display.GZIP] = {"sha256": sha256(self.out / display.GZIP), "bytes": 6}
        write_json(self.out / "manifest.json", manifest)
        with self.assertRaises(gzip.BadGzipFile):
            pilot.verify(self.out)
        self.assertEqual(pilot.verify(self.base, self.pin), self.pin)
