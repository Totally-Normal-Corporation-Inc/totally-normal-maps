from dataclasses import replace
import hashlib
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from totally_normal_maps.api import Settings, create_app
from .api_fixture import make_release
from .test_cover_candidates import ROW, catalogue

ROUTE = "/v1/cover-candidates"


class CoverAPITests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        _, release, cls.version = make_release(temp.name)
        cls.path = Path(temp.name) / "covers.json"
        cls.body = catalogue(dict(ROW, area_id="ca-csd-2401001", property="P3012", code="2401001")).encode()
        cls.digest = hashlib.sha256(cls.body).hexdigest()
        with patch.dict(os.environ, {"MAPS_DATASET": str(release), "MAPS_MANIFEST_SHA256": cls.version,
                                     "MAPS_COVER_CATALOGUE": str(cls.path),
                                     "MAPS_COVER_CATALOGUE_SHA256": cls.digest}, clear=True):
            cls.settings = Settings.from_env()

    def setUp(self):
        self.path.write_bytes(self.body)

    def client(self, **overrides):
        return TestClient(create_app(replace(self.settings, **overrides)), base_url="http://localhost",
                          client=("127.0.0.1", 12345))

    def test_protected_immutable_snapshot_and_conditional_reads(self):
        key = "synthetic-test-token-" + "x" * 40
        etag = f'"{self.digest}"'
        with self.client(mode="production", tokens={"test": key}) as client:
            self.assertEqual(client.get(ROUTE, headers={"If-None-Match": etag}).status_code, 401)
            self.assertEqual(client.head(ROUTE).status_code, 401)
            client.headers["Authorization"] = "Bearer " + key
            self.path.write_bytes(b"changed on disk")
            response = client.get(ROUTE)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.content, self.body)
            self.assertEqual(response.headers["etag"], etag)
            self.assertEqual(response.headers["x-maps-dataset-version"], self.version)
            self.assertEqual(response.headers["cache-control"], "private, no-store")
            self.assertIn("Authorization", response.headers["vary"])
            head = client.head(ROUTE)
            self.assertEqual(head.content, b"")
            self.assertEqual(int(head.headers["content-length"]), len(self.body))
            self.assertEqual(head.headers["etag"], etag)
            for method in (client.get, client.head):
                self.assertEqual(method(ROUTE, headers={"If-None-Match": "W/" + etag}).status_code, 304)
                self.assertEqual(method(ROUTE, headers={"If-None-Match": etag, "If-Match": '"wrong"'}).status_code, 412)
            self.assertEqual(client.get(ROUTE + "?area_id=x").status_code, 422)
            self.assertEqual(client.post(ROUTE).status_code, 405)
            spec = client.get("/openapi.json").json()
            for method in ("head", "get"):
                operation = spec["paths"][ROUTE][method]
                self.assertEqual(operation["security"], [{"BearerAuth": []}])
                self.assertIn("If-None-Match", [p["name"] for p in operation["parameters"]])
            self.assertIn("schema", spec["components"]["schemas"]["CoverCatalogue"]["properties"])

    def test_not_enabled_by_default(self):
        with self.client(cover_catalogue=None, cover_catalogue_sha256=None) as client:
            self.assertEqual(client.get(ROUTE).status_code, 404)
            self.assertEqual(client.get("/v1/countries").status_code, 200)

    def test_bad_snapshot_is_isolated_from_lookups(self):
        for override in ({"cover_catalogue_sha256": None}, {"cover_catalogue_sha256": "0" * 64},
                         {"cover_catalogue": self.path.with_name("missing.json")}):
            with self.subTest(override=override), self.assertLogs("totally_normal_maps.api", level="ERROR"):
                with self.client(**override) as client:
                    self.assertEqual(client.get(ROUTE, headers={"If-None-Match": "*"}).status_code, 503)
                    self.assertEqual(client.get("/readyz").status_code, 200)
                    self.assertEqual(client.get("/v1/areas/ca-csd-2401001").status_code, 200)
