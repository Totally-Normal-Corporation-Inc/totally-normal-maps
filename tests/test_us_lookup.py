"""US HTTP contract on a local synthetic release. No external data or credentials."""
from pathlib import Path
import secrets
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
import shapely

from tests.test_us_pilot import fixture
from totally_normal_maps.api import Settings
from totally_normal_maps.catalogue import read_json, write_json
from totally_normal_maps.circle import CircleUnavailable
from us_maps import pilot
from us_maps.api import create_app


class LookupTests(unittest.TestCase):
    def start(self, *, gap=False, disputed=False):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        # A CDP with a hole and a separate island; only full filled geometry counts.
        island = shapely.box(-77.80, 37.20, -77.77, 37.23)
        area = shapely.box(-77.85, 37.58, -77.55, 37.90)
        hole = shapely.box(-77.78, 37.65, -77.62, 37.82)
        shape = shapely.MultiPolygon([area.difference(hole), island])
        lock = fixture(root, third_place=None if gap else shape, adjacent_state=True)
        if disputed:
            source = read_json(lock)
            source["reviewed_geometry_issues"]["us-place-5100003"] = "boundary_disagreement"
            write_json(lock, source)
        self.enterContext(patch.object(pilot, "SOURCE_LOCK", lock))
        directory = root / "release"
        self.version = pilot.build(root, directory)
        self.pin = f'"{self.version}"'
        token = secrets.token_urlsafe(32)
        settings = Settings(dataset=directory, manifest_sha256=self.version, tokens={"consumer": token},
                            allowed_hosts=("testserver",))
        self.app = create_app(settings)
        self.client = self.enterContext(TestClient(self.app))
        self.client.headers["Authorization"] = "Bearer " + token

    def test_partial_pilot_lists_known_place_without_claiming_metro_coverage(self):
        self.start(gap=True)
        result = self.client.get("/v1/areas/us-place-5100003").json()["area"]
        self.assertEqual(result["unavailable_reason"], "missing_geometry")
        self.assertFalse(result["display_package_available"])
        self.assertEqual(result["cbsa_ids"], [])
        self.assertEqual(self.client.get("/v1/display-groups/").json()["items"], [])
        self.assertNotIn("group_catalogue", self.client.get("/v1/datasets/current/summary").json()["operations"])

    def point(self, x, y):
        return self.client.post("/v1/lookup", json={"longitude": x, "latitude": y})

    def reach(self, x, y, radius=1000, *, headers=None, **extra):
        return self.client.post("/v1/lookup/circle", headers=headers, json={
            "longitude": x, "latitude": y, "radius_m": radius, **extra})

    def test_point_shared_edges_rural_and_holes(self):
        self.start()
        result = self.point(-77, 37.4).json()
        self.assertEqual(result["matches"], {"state": ["us-state-51"], "county": ["us-county-51001", "us-county-51003"],
                                             "place": ["us-place-5100001"]})
        self.assertEqual(self.point(-76.4, 37.4).json()["matches"]["place"], ["us-place-5100001"])
        self.assertEqual(self.point(-75.5, 37.4).json()["matches"], {"state": ["us-state-51"],
                         "county": ["us-county-51501"], "place": ["us-place-5100002"]})
        self.assertEqual(self.point(-77.7, 37.7).json()["matches"]["place"], [])
        self.assertEqual(self.point(-77.79, 37.21).json()["matches"]["place"], ["us-place-5100003"])
        self.assertEqual(self.point(-79, 37.4).status_code, 409)
        self.assertEqual(self.point(-75, 37.5).json()["matches"]["state"], ["us-state-24", "us-state-51"])
        self.assertEqual(self.reach(-75, 37.5).json()["total"], 2)

    def test_circle_completeness_edges_and_pagination(self):
        self.start()
        first = self.reach(-76.00, 37.4, limit=1)
        self.assertEqual(first.status_code, 200)
        self.assertEqual(first.json()["items"], [{"id": "us-place-5100001", "level": "place"}])
        self.assertEqual((first.json()["total"], first.json()["next_offset"]), (2, 1))
        self.assertEqual(self.reach(-76, 37.4, offset=1).status_code, 428)
        headers = {"If-Match": self.pin, "If-Circle-Revision": "1"}
        last = self.reach(-76, 37.4, offset=1, headers=headers).json()
        self.assertEqual(last["items"], [{"id": "us-place-5100002", "level": "place"}])
        self.assertIsNone(last["next_offset"])
        self.assertEqual(self.reach(-76, 37.4, offset=2, headers=headers).json()["items"], [])
        self.assertEqual(self.reach(-76, 37.4, offset=3, headers=headers).status_code, 422)
        self.assertEqual(self.reach(-77.7, 37.7).json()["total"], 0)
        self.assertEqual(self.reach(-77.79, 37.21).json()["total"], 1)
        self.assertEqual(self.reach(-77.7, 37.7, 10000).json()["total"], 1)
        for r in [self.reach(-77.9, 37.5, 20000), self.reach(-79, 37.5)]:
            self.assertEqual(r.status_code, 409)
            self.assertEqual(r.json()["reason"], "outside_pilot_coverage")
            self.assertNotIn("items", r.json())

    def test_compact_circle_ids_share_coverage_and_pin_rules(self):
        self.start()
        def compact(**options):
            return self.reach(-76, 37.4, representation="ids", **options)

        response = compact()
        page = response.raise_for_status().json()
        self.assertEqual(page["ids"], ["us-place-5100001", "us-place-5100002"])
        self.assertEqual(page["query"], self.reach(-76, 37.4).json()["query"])
        self.assertEqual((page["limit"], page["next_offset"]), (1000, None))
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertNotIn("items", page)
        self.assertEqual(compact(limit=1001).status_code, 422)
        self.assertEqual(compact(limit=1).json()["next_offset"], 1)
        self.assertEqual(compact(offset=1).status_code, 428)
        self.assertEqual(compact(offset=1, headers={"If-Match": self.pin}).json()["ids"], page["ids"][1:])
        self.assertEqual(compact(headers={"If-Circle-Revision": "2"}).status_code, 412)
        gap = self.reach(-79, 37.4, representation="ids")
        self.assertEqual(gap.status_code, 409)
        self.assertNotIn("ids", gap.json())
        with patch("us_maps.api.MAX_RESPONSE_BYTES", 10):
            self.assertEqual(compact().status_code, 503)

    def test_footprint_boundary_and_hole_when_envelope_protrudes(self):
        self.start()
        # A corner of the envelope cuts the diagonal, but the disk stays within.
        triangle = shapely.Polygon([(-77, 37), (-75, 37), (-77, 39)])
        data = self.app.state.dataset
        data.footprints = shapely.STRtree([triangle])
        self.assertEqual(self.reach(-76.05, 37.9, 10000).status_code, 200)
        self.assertEqual(self.reach(-76.05, 37.9, 14000).status_code, 409)
        ring = shapely.box(-78, 37, -75, 38).difference(shapely.box(-77.01, 37.49, -76.99, 37.51))
        data.footprints = shapely.STRtree([ring])
        self.assertEqual(self.reach(-77.1, 37.5, 10000).status_code, 409)
        self.assertEqual(self.reach(-77.1, 37.5).status_code, 200)

    def test_missing_place_uses_jurisdiction(self):
        self.start(gap=True)
        self.check_gap()

    def test_disagreement_uses_jurisdiction(self):
        self.start(disputed=True)
        self.check_gap()

    def check_gap(self):
        self.assertEqual(self.point(-74.9, 37.5).status_code, 200)
        self.assertEqual(self.reach(-74.9, 37.5).status_code, 200)
        for r in (self.point(-75.5, 37.5), self.reach(-75.5, 37.5), self.reach(-74.995, 37.5)):
            self.assertEqual(r.status_code, 409)
            self.assertEqual(r.json()["affected_state_ids"], ["us-state-51"])
            self.assertEqual(r.json()["reason"], "uncertain_place_geometry")
            self.assertNotIn("items", r.json())

    def test_input_access_and_capability_contract(self):
        self.start()
        summary = self.client.get("/v1/datasets/current/summary")
        self.assertEqual(summary.json()["operations"], {"place_circle": 1, "point_lookup": 1, "area_catalogue": 1, "lookup_verify": 1})
        self.assertEqual(summary.headers["X-Maps-Dataset-Version"], self.version)
        self.assertEqual(summary.headers["Cache-Control"], "no-store")
        for params in ({"layer": "administrative"}, {"level": "county"}, {"limit": 101}, {"offset": True}, {"extra": 1}):
            self.assertEqual(self.reach(-76, 37.4, **params).status_code, 422)
        self.assertEqual(self.reach(-76, 37.4, 999).status_code, 422)
        self.assertEqual(self.point(-181, 37.4).status_code, 422)
        self.assertEqual(self.client.get("/v1/datasets/current/summary?layer=other").status_code, 422)
        self.assertEqual(self.reach(-76, 37.4, headers={"If-Circle-Revision": "2"}).status_code, 412)
        self.assertEqual(self.reach(-76, 37.4, headers=[("If-Match", self.pin)] * 2).status_code, 422)
        self.assertEqual(self.reach(-76, 37.4, headers={"If-Match": '"old"'}).status_code, 412)
        del self.client.headers["Authorization"]
        for path in ["/v1/datasets/current/summary", "/v1/lookup", "/v1/lookup/circle"]:
            r = self.client.request("GET" if path.endswith("summary") else "POST", path, headers={"If-Match": '"old"'})
            self.assertEqual(r.status_code, 401)

    def test_read_only_and_capacity(self):
        self.start()
        with patch("sqlite3.connect", side_effect=AssertionError("request opened SQLite")):
            self.assertEqual(self.point(-76, 37.4).status_code, 200)
            self.assertEqual(self.reach(-76, 37.4).status_code, 200)
        slots = self.app.state.dataset.slots
        with slots, slots:
            busy = self.reach(-76, 37.4)
            self.assertEqual(busy.status_code, 503)
            self.assertEqual(busy.headers["Retry-After"], "5")
        with patch("us_maps.lookup.Budget.check", side_effect=CircleUnavailable()):
            self.assertEqual(self.reach(-76, 37.4).status_code, 503)
        self.assertEqual(self.reach(-76, 37.4).status_code, 200)
