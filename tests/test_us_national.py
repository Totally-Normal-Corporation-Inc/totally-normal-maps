"""National release regression tests with two adjacent synthetic jurisdictions."""
from contextlib import closing
from pathlib import Path
import shutil
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import shapely

from tests.test_us_pilot import fixture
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
