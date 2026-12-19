"""National release regression tests with two adjacent synthetic jurisdictions."""
from contextlib import closing
import hashlib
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
from totally_normal_maps.area_links import AreaLinks, LinkCatalogue
from us_maps.api import create_app
from us_maps.catalogue import USCatalogue
from us_maps import display, distribution, national, pilot
from us_maps.lookup import DiskLayerIndex, Incomplete, PlaceCircle, USLookup
from totally_normal_maps.catalogue import read_json
from totally_normal_maps.circle import Budget, CirclePredicate
from totally_normal_maps.display_packages import file_signature


class NationalTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        lock = fixture(self.root, adjacent_state=True, third_place=shapely.box(-77.9, 37.7, -77.75, 37.8))
        self.enterContext(patch.object(pilot, "NATIONAL_LOCK", lock))
        self.enterContext(patch.object(display, "MEMBERS", ("us-place-5100001", "us-place-5100003")))
        self.release = self.root / "release"
        self.version = national.build(self.root, self.release)
        self.path = self.release / "catalogue.sqlite3"

    def test_municipal_links_accept_only_current_us_places(self):
        token = secrets.token_urlsafe(32)
        path = self.root / "links.json"
        for identity, expected in (("us-place-5100001", 200), ("us-state-51", 503),
                                   ("us-place-5199999", 503), ("ca-csd-2401001", 503)):
            with self.subTest(identity=identity):
                item = AreaLinks(area_id=identity, wikidata="Q1", websites=["https://city.example.org"],
                                 commons_categories=[], osm_relations=[])
                body = LinkCatalogue(dataset_version=self.version, items=[item]).model_dump_json().encode()
                path.write_bytes(body)
                settings = Settings(dataset=self.release, manifest_sha256=self.version, tokens={"reader": token},
                                    allowed_hosts=("testserver",), area_links=path,
                                    area_links_sha256=hashlib.sha256(body).hexdigest())
                with TestClient(create_app(settings, root_path="/us")) as client:
                    client.headers.update({"Authorization": "Bearer " + token, "If-Match": f'"{self.version}"'})
                    response = client.get("/us/v1/area-links?offset=0")
                    self.assertEqual(response.status_code, expected)
                    if expected == 200:
                        self.assertEqual(response.json()["items"], [item.model_dump()])
                    self.assertEqual(client.get("/us/v1/areas/us-place-5100001").status_code, 200)

    def test_search_and_group_contract(self):
        token = secrets.token_urlsafe(32)
        settings = Settings(dataset=self.release, manifest_sha256=self.version, tokens={"reader": token},
                            allowed_hosts=("testserver",))
        client = self.enterContext(TestClient(create_app(settings, root_path="/us")))
        client.headers["Authorization"] = "Bearer " + token
        summary = client.get("/us/v1/datasets/current/summary").json()
        areas, groups = (summary["links"][key] for key in ("areas", "display_groups"))
        ranked = dict(level="place", q="Same-Name, MD", search_mode="ranked")
        scoped = client.get(areas, params=ranked).raise_for_status().json()
        self.assertEqual([a["id"] for a in scoped["items"]], ["us-place-2400001"])
        self.assertEqual(client.get(areas, params={**ranked, "parent_id": "us-state-51"}).json()["total"], 0)
        self.assertEqual(client.head(areas, params=ranked).status_code, 200)
        for query, scope in (("---", "within_id"), (", MD", "parent_id")):
            with self.subTest(query=query, scope=scope):
                empty = {**ranked, "q": query}
                self.assertEqual(client.get(areas, params=empty).raise_for_status().json()["total"], 0)
                self.assertEqual(client.get(areas, params={**empty, scope: "us-unknown"}).status_code, 404)
        self.assertEqual(client.get(areas + "?search_mode=ranked&search_mode=catalogue").status_code, 422)
        params = dict(level="place", q="sÁmE nAmE", limit=2)
        first = client.get(areas, params=params)
        page = first.json()
        self.assertEqual((page["total"], page["next_offset"]), (4, 2))
        self.assertEqual(client.head(areas, params=params).headers["content-length"], str(len(first.content)))
        self.assertIn("no-store", first.headers["cache-control"])
        cached = {"If-None-Match": first.headers["etag"]}
        self.assertEqual(client.get(areas, params=params, headers=cached).status_code, 304)
        self.assertEqual(client.get(areas, params=params, headers={**cached, "Authorization": ""}).status_code, 401)
        self.assertEqual(client.get(areas, params=params, headers={**cached, "If-Match": '"stale"'}).status_code, 412)
        self.assertEqual(client.get(areas, params={**params, "offset": 2}).status_code, 428)
        client.headers.update({"If-Match": f'"{self.version}"', "If-Catalogue-Version": page["catalogue_version"]})
        self.assertEqual(client.get(groups, headers={"If-Catalogue-Version": "stale"}).status_code, 412)
        second = client.get(areas, params={**params, "offset": 2}).json()
        all_ids = [r["id"] for r in page["items"] + second["items"]]
        self.assertEqual(all_ids, sorted(set(all_ids)))
        self.assertIsNone(second["next_offset"])
        # A page budget that fits one whole place must still lead to the next record.
        one = client.get(areas, params={**params, "limit": 1})
        with patch("us_maps.catalogue.PAGE_BYTES", len(one.content)):
            short = client.get(areas, params=params).raise_for_status().json()
            self.assertEqual(short["items"], one.json()["items"])
            self.assertEqual(short["next_offset"], 1)
        self.assertEqual(summary["cbsa_source"]["boundary_date"], summary["boundary_date"])
        answer = client.get(groups, params=dict(kind="metropolitan", q="washington", state_id="us-state-24")).json()
        self.assertEqual(answer["total"], 1)
        metro = answer["items"][0]
        self.assertEqual(metro["id"], "us-cbsa-47900")
        self.assertEqual(metro["state_ids"], ["us-state-24", "us-state-51"])
        self.assertEqual(metro["place_ids"], all_ids)
        self.assertEqual(metro["map"], dict(status="unsupported", reason="package_not_built", anchor_id=None, bbox=None))
        county = metro["county_ids"][0]
        scoped = client.get(areas, params=dict(level="place", within_id=county)).json()["items"]
        self.assertEqual([r["id"] for r in scoped], ["us-place-2400001"])
        self.assertEqual(client.get(areas, params={"parent_id": county}).json()["total"], 0)
        self.assertEqual(scoped[0], client.get(areas + "/" + scoped[0]["id"]).json()["area"])
        self.assertEqual(scoped[0]["cbsa_ids"], [metro["id"]])
        by_group = client.get(areas, params=dict(level="place", within_id=metro["id"])).json()
        self.assertEqual([r["id"] for r in by_group["items"]], all_ids)
        self.assertEqual(client.get(areas, params=dict(level="place", parent_id="us-state-51")).json()["total"], 3)
        core, = client.get(groups, params={"kind": "curated"}).json()["items"]
        anchor = core["map"]["anchor_id"]
        self.assertEqual(core["map"]["status"], "ready")
        self.assertEqual(len(core["map"]["bbox"]), 4)
        self.assertIn(anchor, core["place_ids"])
        self.assertEqual(client.get(areas + "/" + anchor + "/display-package").json()["bundle_id"], core["id"])
        self.assertEqual(client.get(groups, params={"kind": "micropolitan"}).json()["total"], 0)
        for url in (areas + "?q=a&q=b", areas + "?limit=501", groups + "?limit=26", groups + "?unknown=1"):
            self.assertEqual(client.get(url).status_code, 422)
        self.assertEqual(client.get(areas, params={"within_id": "us-unknown"}).status_code, 404)
        self.assertEqual(client.get(areas + "/us-place-unknown").status_code, 404)

    def test_ranked_place_search_by_state_name_and_abbreviation(self):
        from totally_normal_maps.area_search import NameIndex
        from us_maps.catalogue import POSTAL
        rows = {'a': {'name': 'Portland', 'state_id': '23'}, 'b': {'name': 'Portland', 'state_id': '41'}}
        index = NameIndex(rows, {'23': ('Maine', POSTAL['23']), '41': ('Oregon', POSTAL['41'])})
        for query in ('Portland, OR', 'Portland Oregon', 'Portl or'):
            self.assertEqual(index.ranked(rows, query), ['b'])
        self.assertEqual(index.ranked(rows, 'Portland'), ['a', 'b'])
        rows = {'a': {'name': 'Orange County', 'state_id': '06'},
                'b': {'name': 'Orange', 'state_id': '08'}}
        index = NameIndex(rows, {'08': ('Colorado', POSTAL['08'])})
        self.assertEqual(index.ranked(rows, 'Orange, CO'), ['b'])

    def test_multicounty_place_can_belong_to_two_cbsas(self):
        with closing(sqlite3.connect(self.path)) as db:
            uid = "us-place-5100001"
            counties = db.execute("SELECT county_id FROM place_counties WHERE place_id=? ORDER BY county_id", (uid,)).fetchall()
            self.assertEqual(len(counties), 2)
            db.execute("UPDATE areas SET cbsafp='45000' WHERE id=?", counties[0])
            cat = USCatalogue(db, self.version, "2026-01-01", True, None)
            self.assertEqual(cat.area(uid)["cbsa_ids"], ["us-cbsa-45000", "us-cbsa-47900"])
            self.assertEqual(cat.groups["us-cbsa-45000"]["kind"], "micropolitan")
            self.assertIn(uid, cat.groups["us-cbsa-45000"]["place_ids"])
            db.execute("UPDATE areas SET cbsafp=NULL WHERE id=?", counties[0])
            self.assertNotIn("us-cbsa-45000", USCatalogue(db, self.version, "2026-01-01", True, None).groups)
            db.execute("UPDATE areas SET cbsafp='99999' WHERE id=?", counties[0])
            with self.assertRaisesRegex(ValueError, "Missing Census"):
                USCatalogue(db, self.version, "2026-01-01", True, None)
            with self.assertRaisesRegex(ValueError, "vintage"):
                USCatalogue(db, self.version, "2027-01-01", True, None)

    def test_distribution_roundtrip(self):
        options = dict(manifest_sha256=self.version, repository='example/maps', tag='dataset-us-fixture',
                       notice=distribution.NOTICE)
        package = self.root / 'package'
        lock = distribution.package_dataset(self.release, package, **options)
        self.assertEqual(lock, distribution.package_dataset(self.release, self.root / 'repeat', **options))
        pin = {'format': pilot.NATIONAL_FORMAT, 'manifest_sha256': self.version}
        out = self.root / 'unpacked'
        with patch.object(distribution, 'read_pin', return_value=pin):
            with self.assertRaisesRegex(ValueError, 'pin'):
                distribution.unpack_current({**lock, 'manifest_sha256': '0' * 64}, out)
            distribution.unpack_current(lock, out, archive=package / lock['asset'])
        self.assertEqual(pilot.verify(out / 'dataset', self.version), self.version)
        self.assertEqual((out / 'NOTICE.md').read_bytes(), distribution.NOTICE.read_bytes())
        manifest = read_json(self.release / 'manifest.json')
        manifest['files']['source.zip'] = manifest['files']['inventory.json']
        with self.assertRaisesRegex(ValueError, 'inventory'):
            distribution.validate_manifest(manifest)

    def test_disk_index_matches_cross_state_and_rural_assignments(self):
        lookup = USLookup(self.release, self.version)
        self.assertEqual(lookup.summary["area_counts_by_statefp"]["24"]["place"], 1)
        self.assertEqual(lookup.point(-75, 37.5)["matches"]["state"], ["us-state-24", "us-state-51"])
        self.assertEqual(lookup.point(-74.2, 37.5)["matches"]["place"], [])
        body = PlaceCircle(longitude=-75, latitude=37.5, radius_m=1000)
        self.assertEqual([r["id"] for r in lookup.circle(body)["items"]], ["us-place-2400001", "us-place-5100002"])
        with self.assertRaisesRegex(Incomplete, "outside_pilot_coverage"):
            lookup.point(-79, 37.5)
        self.assertEqual(national.build(self.root, self.root / "repeat"), self.version)

    def test_missing_or_moved_index_fails_before_pinning(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            part, = db.execute("SELECT min(part) FROM part_bounds").fetchone()
            db.execute("UPDATE part_bounds SET west=20,east=21 WHERE part=?", (part,))
            with self.assertRaisesRegex(ValueError, "Spatial index differs"):
                national.verify_preparation(db)
            db.execute("DELETE FROM part_bounds WHERE part=?", (part,))
            with self.assertRaisesRegex(ValueError, "Incomplete national spatial index"):
                national.check_index(db)
        with self.assertRaisesRegex(ValueError, "integrity"):
            pilot.verify(self.release, self.version)

    def test_running_worker_rejects_a_replaced_catalogue(self):
        lookup = USLookup(self.release, self.version)
        self.assertTrue(lookup.is_ready())
        replacement = self.root / "replacement.sqlite3"
        shutil.copyfile(self.path, replacement)
        with closing(sqlite3.connect(replacement)) as db, db:
            db.execute("DELETE FROM part_bounds")
        replacement.replace(self.path)
        self.assertFalse(lookup.is_ready())
        with self.assertRaisesRegex(RuntimeError, "changed after verification"):
            lookup.point(-75, 37.5)
        with self.assertRaisesRegex(RuntimeError, "changed after verification"):
            lookup.circle(PlaceCircle(longitude=-75, latitude=37.5, radius_m=1000))

    def test_extra_index_entries_and_artificial_footprint_seams_fail_verification(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            part = db.execute("SELECT max(part)+1 FROM part_area").fetchone()[0]
            db.execute("INSERT INTO part_area VALUES (?, 'us-state-51')", (part,))
            db.execute("INSERT INTO part_bounds VALUES (?, -78, -75, 37, 38)", (part,))
            with self.assertRaisesRegex(ValueError, "Incomplete national spatial index"):
                national.check_index(db)
            db.execute("DELETE FROM footprint")
            db.execute("INSERT INTO footprint(wkb) SELECT assignment_wkb FROM areas WHERE layer='state'")
            with self.assertRaisesRegex(ValueError, "footprint differs"):
                national.verify_preparation(db)

    def test_coextensive_county_and_distinct_county_subdivision_roles(self):
        areas = pilot.read_areas(self.root, read_json(pilot.NATIONAL_LOCK), national=True)
        place = areas["us-place-5100002"]
        county = areas["us-county-51501"]
        county.fields["CLASSFP"] = "H6"
        place.fields["CLASSFP"] = "C1"
        links = pilot.county_links(areas, national=True)
        self.assertIn((place.id, county.id, 1), links)
        place.fields["CLASSFP"] = "C5"
        place.geometry = shapely.box(-75.9, 37.2, -75.4, 37.8)
        self.assertIn((place.id, county.id, 0), pilot.county_links(areas, national=True))

    def test_dateline_search_uses_both_envelopes_and_deduplicates_islands(self):
        islands = shapely.MultiPolygon([shapely.box(179.91, 51.8, 179.97, 52),
                                        shapely.box(-179.97, 51.8, -179.91, 52)])
        uid = "us-place-5100001"
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("DELETE FROM part_bounds WHERE part IN (SELECT part FROM part_area WHERE area_id=?)", (uid,))
            db.execute("DELETE FROM part_area WHERE area_id=?", (uid,))
            db.execute("UPDATE areas SET assignment_wkb=? WHERE id=?", (shapely.to_wkb(islands), uid))
            national.insert_bounds(db, {uid: pilot.Area(uid, "place", "incorporated_place", {}, islands)})
        index = DiskLayerIndex(self.path, "place", file_signature(self.path))
        for lon in (-179.999, 179.999):
            predicate = CirclePredicate(lon, 51.9, 10000, Budget())
            self.assertEqual(len(predicate.envelopes), 2)
            self.assertEqual(index.in_circle(predicate), {uid})

    def test_regional_coordinate_operations_and_county_classes(self):
        for state, point in (("02", (173, 52)), ("02", (-176, 52)), ("15", (-157, 21))):
            shape = shapely.box(point[0], point[1], point[0] + .01, point[1] + .01)
            result = national.assignment_geometry(shape, state)
            self.assertTrue(result.is_valid)
            self.assertGreater(result.hausdorff_distance(shape), 1e-7)
            self.assertLess(result.hausdorff_distance(shape), .0001)
        for code, lsad, kind in (("H5", "PL", "county_equivalent"), ("H1", "15", "county_equivalent"),
                                 ("H4", "06", "county"), ("C7", "25", "independent_city")):
            self.assertEqual(pilot.kind_for("county", {"MTFCC": "G4020", "STATEFP": "09", "CLASSFP": code,
                                                      "LSAD": lsad}, national=True), kind)
