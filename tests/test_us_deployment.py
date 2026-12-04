"""US release and runtime isolation tests using a local synthetic dataset."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import secrets
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from tests.test_us_pilot import fixture
from totally_normal_maps.catalogue import read_json, write_json
from us_maps import deployment, pilot
from us_maps.api import create_app


class DeploymentTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(pilot, "SOURCE_LOCK", fixture(self.root)))
        self.base = self.root / "base"
        self.version = pilot.build(self.root, self.base)
        self.lock = self.root / "deployment-lock.json"
        write_json(self.lock, {"schema_version": 1, "country": "US",
                               "current": {"format": pilot.RELEASE_FORMAT, "manifest_sha256": self.version},
                               "previous": {"format": pilot.RELEASE_FORMAT, "manifest_sha256": "0" * 64}})
        self.enterContext(patch.object(deployment, "LOCK", self.lock))
        self.bundle = self.root / "bundle"
        deployment.assemble(self.base, self.bundle, "current")

    @contextmanager
    def configuration(self, tokens, **extra):
        with patch.dict(os.environ, {"US_MAPS_API_TOKENS": json.dumps(tokens),
                                     "US_MAPS_ALLOWED_HOSTS": "testserver", **extra}, clear=True):
            yield deployment.settings_for_bundle(self.bundle)

    def test_failed_candidate_leaves_previous_release_usable(self):
        candidate = self.root / "candidate"
        with self.assertRaisesRegex(ValueError, "pin"):
            deployment.assemble(self.base, candidate, "previous")
        self.assertFalse(candidate.exists())
        self.assertEqual(pilot.verify(self.bundle / "dataset"), self.version)
        with self.assertRaises(ValueError):
            deployment.assemble(self.base, self.bundle, "current")
        record = read_json(self.bundle / "active.json")
        record["selection"] = "previous"
        write_json(self.bundle / "active.json", record)
        with self.assertRaisesRegex(ValueError, "differs"):
            deployment.settings_for_bundle(self.bundle)

    def test_country_format_and_digest_are_checked(self):
        lock = read_json(self.lock)
        lock["country"] = "CA"
        write_json(self.lock, lock)
        with self.assertRaisesRegex(ValueError, "US dataset lock"):
            deployment.read_pin("current")
        lock["country"] = "US"
        lock["current"]["format"] = pilot.DISPLAY_FORMAT
        write_json(self.lock, lock)
        with self.assertRaisesRegex(ValueError, "format"):
            deployment.assemble(self.base, self.root / "candidate", "current")
        lock["current"]["manifest_sha256"] = "unversioned"
        write_json(self.lock, lock)
        with self.assertRaisesRegex(ValueError, "release pin"):
            deployment.read_pin("current")

    def test_health_auth_pins_and_independent_quotas(self):
        keys = {name: secrets.token_urlsafe(32) for name in ("one", "two", "foreign")}
        with self.configuration({"one": keys["one"], "two": keys["two"]}, US_MAPS_REQUESTS_PER_MINUTE="2",
                                MAPS_API_TOKENS=json.dumps({"ca": keys["foreign"]}),
                                MAPS_REQUESTS_PER_MINUTE="1", MAPS_ALLOWED_HOSTS="somewhere.invalid",
                                MAPS_MANIFEST_SHA256="ignored") as settings:
            app = create_app(settings)
            with TestClient(app) as c:
                ready = c.get("/readyz")
                self.assertEqual(ready.json(), {"status": "ready", "country": "US", "dataset_version": self.version})
                self.assertEqual(ready.headers["Cache-Control"], "no-store")
                self.assertEqual(c.get("/healthz").status_code, 200)
                path = "/v1/datasets/current/summary"
                def query(name, pin):
                    return c.get(path, headers={"Authorization": "Bearer " + keys[name], "If-Match": f'"{pin}"'})
                self.assertEqual(query("foreign", self.version).status_code, 401)
                self.assertEqual(query("one", self.version).status_code, 200)
                self.assertEqual(query("one", "old").status_code, 412)
                limited = query("one", self.version)
                self.assertEqual(limited.status_code, 429)
                self.assertIn("Retry-After", limited.headers)
                self.assertEqual(query("two", self.version).status_code, 200)
            with TestClient(app, base_url="http://somewhere.invalid") as c:
                self.assertEqual(c.get(path, headers={"Authorization": "Bearer " + keys["two"]}).status_code, 400)
            # No lifespan means the data/index has not been loaded.
            c = TestClient(app)
            self.addCleanup(c.close)
            self.assertEqual(c.get("/readyz").status_code, 503)

    def test_canadian_configuration_cannot_start_us_service(self):
        with patch.dict(os.environ, {"MAPS_API_TOKENS": json.dumps({"ca": secrets.token_urlsafe(32)})}, clear=True):
            with self.assertRaisesRegex(ValueError, "tokens"):
                deployment.settings_for_bundle(self.bundle)
