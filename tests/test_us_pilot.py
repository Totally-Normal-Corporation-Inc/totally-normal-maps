"""Offline US pilot tests using synthetic TIGER-shaped archives."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from zipfile import ZipFile

import numpy as np
from pyogrio.raw import write
import shapely

from totally_normal_maps.catalogue import read_json, sha256, write_json
from us_maps import pilot


def fixture(root, *, third_place=None, adjacent_state=False):
    state = shapely.box(-78, 37, -75, 38)
    a, b, c = [shapely.box(x, 37, x + 1, 38) for x in (-78, -77, -76)]
    rows = {
        "state": [("51", "00", "", "G4000", state)],
        "county": [("51001", "06", "H1", "G4020", a), ("51003", "06", "H1", "G4020", b),
                   ("51501", "25", "C7", "G4020", c)],
        "place": [("5100001", "43", "C1", "G4110", shapely.box(-77.5, 37.3, -76, 37.5)),
                  ("5100002", "25", "C7", "G4110", c), ("5100003", "57", "U1", "G4210", third_place)],
    }
    issues = {"us-place-5100003": "missing_geometry"} if third_place is None else {}
    lock = {"boundary_date": "2026-01-01", "product": "Synthetic pilot", "attribution": "Synthetic fixture",
            "documentation": "https://example.org/fixture", "source_crs": "EPSG:4269", "expected_counts": {"51": {"state": 1, "county": 3, "place": 3}},
            "reviewed_geometry_issues": issues, "files": []}
    if adjacent_state:
        adjacent = shapely.box(-75, 37, -74, 38)
        rows["state"].append(("24", "00", "", "G4000", adjacent))
        rows["county"].append(("24001", "06", "H1", "G4020", adjacent))
        rows["md_place"] = [("2400001", "57", "U1", "G4210", shapely.box(-75, 37.2, -74.6, 37.8))]
        lock["expected_counts"]["24"] = {"state": 1, "county": 1, "place": 1}
    for source, features in rows.items():
        layer = source.split("_")[-1]
        name = source + "_test"
        fields = ["GEOID", "LSAD", "CLASSFP", "MTFCC", "STATEFP", "GEOIDFQ", "NAME", "FUNCSTAT"]
        records = [(*f[:4], f[0][:2], f[0], "Same Name", "A") for f in features]
        cols = [np.array(col, dtype=object) for col in zip(*records)]
        if layer == "county":
            fields.append("CBSAFP")
            cols.append(np.array(["47900"] * len(features), dtype=object))
        write(root / (name + ".shp"), shapely.to_wkb([f[4] for f in features]), cols, fields,
              geometry_type="Polygon", crs="EPSG:4269", driver="ESRI Shapefile")
        archive = root / (name + ".zip")
        with ZipFile(archive, "w") as z:
            for path in sorted(root.glob(name + ".*")):
                if path != archive:
                    z.write(path, path.name)
        lock["files"].append({"layer": layer, "scope": features[0][0][:2] if layer == "place" else "us",
                              "filename": archive.name, "bytes": archive.stat().st_size, "sha256": sha256(archive)})
    pin = root / "lock.json"
    write_json(pin, lock)
    return pin


class PilotTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.pin = fixture(self.root)
        self.enterContext(patch.object(pilot, "SOURCE_LOCK", self.pin))
        self.release = self.root / "release"

    def test_roles_gaps_membership_and_rebuild(self):
        version = pilot.build(self.root, self.release)
        self.assertEqual(version, pilot.build(self.root, self.root / "repeat"))
        self.assertEqual(pilot.verify(self.release, version), version)
        with pilot.open_readonly(self.release / "catalogue.sqlite3") as db:
            self.assertEqual(db.execute("SELECT * FROM place_counties ORDER BY place_id,county_id").fetchall(), [
                ("us-place-5100001", "us-county-51001", 0), ("us-place-5100001", "us-county-51003", 0),
                ("us-place-5100002", "us-county-51501", 1)])
            self.assertEqual(db.execute("SELECT count(DISTINCT browse_parent_id) FROM areas WHERE layer='place'").fetchone(), (1,))
            self.assertEqual(db.execute("SELECT assignment_wkb, unavailable_reason, kind FROM areas WHERE geoid='5100003'").fetchone(),
                             (None, "missing_geometry", "census_designated_place"))
        self.assertEqual(read_json(self.release / "inventory.json")["multi_county_places"], 1)
        with self.assertRaisesRegex(ValueError, "already exists"):
            pilot.build(self.root, self.release)
        with self.assertRaisesRegex(ValueError, "version differs"):
            pilot.verify(self.release, "0" * 64)

    def test_source_and_release_tampering(self):
        version = pilot.build(self.root, self.release)
        source = self.root / "place_test.zip"
        raw = source.read_bytes()
        source.write_bytes(raw[:-1] + bytes([raw[-1] ^ 1]))
        failed = self.root / "failed"
        with self.assertRaisesRegex(ValueError, "checksum"):
            pilot.build(self.root, failed)
        self.assertFalse(failed.exists())
        self.assertEqual(pilot.verify(self.release), version)
        (self.release / "inventory.json").write_text("{}")
        with self.assertRaisesRegex(ValueError, "integrity check failed"):
            pilot.verify(self.release)

    def test_unreviewed_and_disputed_geometry(self):
        lock = read_json(self.pin)
        lock["reviewed_geometry_issues"].clear()
        with self.assertRaisesRegex(ValueError, "Unreviewed geometry issue"):
            pilot.read_areas(self.root, lock)
        lock["reviewed_geometry_issues"] = {"us-place-5100003": "missing_geometry", "us-place-5100001": "boundary_disagreement"}
        write_json(self.pin, lock)
        pilot.build(self.root, self.release)
        with pilot.open_readonly(self.release / "catalogue.sqlite3") as db:
            self.assertEqual(db.execute("SELECT assignment_wkb FROM areas WHERE geoid='5100001'").fetchone(), (None,))
            self.assertFalse(db.execute("SELECT 1 FROM place_counties WHERE place_id='us-place-5100001'").fetchone())

    def test_rejects_unverified_relationships(self):
        areas = pilot.read_areas(self.root, read_json(self.pin))
        place = areas["us-place-5100002"]
        place.geometry = shapely.box(-75.9, 37.2, -75.4, 37.8)
        with self.assertRaisesRegex(ValueError, "equivalent roles"):
            pilot.county_links(areas)
        place.geometry = shapely.box(-75.5, 37.2, -74.8, 37.8)
        with self.assertRaisesRegex(ValueError, "Incomplete county coverage"):
            pilot.county_links(areas)

    def test_counties_must_tile_state(self):
        areas = pilot.read_areas(self.root, read_json(self.pin))
        areas["us-county-51003"].geometry = shapely.box(-77.1, 37, -76, 38)
        with self.assertRaisesRegex(ValueError, "do not partition"):
            pilot.county_links(areas)

    def test_changed_source_inventory_and_duplicate_rejected(self):
        lock = read_json(self.pin)
        lock["expected_counts"]["51"]["place"] += 1
        with self.assertRaisesRegex(ValueError, "inventory differs"):
            pilot.read_areas(self.root, lock)
        lock["files"].append(lock["files"][-1])
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            pilot.read_areas(self.root, lock)
