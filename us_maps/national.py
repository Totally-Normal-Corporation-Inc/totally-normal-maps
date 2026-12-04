"""Prepare the 50-state and District of Columbia Census release offline."""
import argparse
from contextlib import closing
import math
from pathlib import Path
import sqlite3

import numpy as np
from pyproj import Transformer
import shapely

from totally_normal_maps.catalogue import geometry_issue, new_directory, read_json, write_json
from . import display, pilot


INDEX_SCHEMA = """
CREATE TABLE part_area (part INTEGER PRIMARY KEY, area_id TEXT NOT NULL REFERENCES areas(id));
CREATE INDEX area_parts ON part_area(area_id);
CREATE VIRTUAL TABLE part_bounds USING rtree(part, west, east, south, north);
CREATE TABLE footprint (part INTEGER PRIMARY KEY, wkb BLOB NOT NULL);
"""

HAWAII = Transformer.from_pipeline("urn:ogc:def:coordinateOperation:EPSG::1252")
ALEUTIANS = Transformer.from_pipeline("urn:ogc:def:coordinateOperation:EPSG::1251")


def assignment_geometry(geometry, state):
    if state not in {"02", "15"}:
        return geometry  # EPSG:1188

    def transform(points):
        x, y = points.T
        # Use identical operations for shared source vertices across all layers.
        use = (np.ones(len(x), dtype=bool) if state == "15" else
               ((x > 0) | (x <= -164.84)) & (y < 54.34))
        result = points.copy()
        if use.any():
            operation = HAWAII if state == "15" else ALEUTIANS
            result[use, 1], result[use, 0] = operation.transform(y[use], x[use], errcheck=True)
        return result

    result = shapely.transform(geometry, transform)
    if geometry_issue(result):
        raise ValueError("Coordinate conversion produced invalid assignment geometry")
    return result


def insert_bounds(db, areas):
    records = []
    bounds = []
    first = db.execute("SELECT coalesce(max(part), 0) + 1 FROM part_area").fetchone()[0]
    for uid, area in sorted(areas.items()):
        if area.layer == "state" or area.issue:
            continue
        for part in shapely.get_parts(area.geometry):
            west, south, east, north = part.bounds
            if not (-180 <= west <= east <= 180 and -90 <= south <= north <= 90) or east - west > 180:
                raise ValueError(f"Invalid or unsplit assignment component in {uid}")
            index = first + len(records)
            records.append((index, uid))
            bounds.append((index, west, east, south, north))
    db.executemany("INSERT INTO part_area VALUES (?,?)", records)
    db.executemany("INSERT INTO part_bounds VALUES (?,?,?,?,?)", bounds)


def check_index(db):
    if (db.execute("SELECT rtreecheck('part_bounds')").fetchone() != ("ok",)
            or db.execute("SELECT part FROM part_area EXCEPT SELECT part FROM part_bounds LIMIT 1").fetchone()
            or db.execute("SELECT part FROM part_bounds EXCEPT SELECT part FROM part_area LIMIT 1").fetchone()
            or db.execute("""SELECT id FROM areas WHERE layer != 'state' AND assignment_wkb IS NOT NULL
                              EXCEPT SELECT area_id FROM part_area LIMIT 1""").fetchone()
            or db.execute("""SELECT 1 FROM part_area p JOIN areas a ON a.id=p.area_id
                              WHERE a.layer='state' OR a.assignment_wkb IS NULL LIMIT 1""").fetchone()
            or not db.execute("SELECT 1 FROM footprint LIMIT 1").fetchone()):
        raise ValueError("Incomplete national spatial index")


def verify_preparation(db):
    """Verify the search bounds against every full component before pinning."""
    states = []
    for uid, layer, wkb in db.execute("SELECT id, layer, assignment_wkb FROM areas WHERE assignment_wkb IS NOT NULL"):
        shape = shapely.from_wkb(wkb)
        if geometry_issue(shape):
            raise ValueError(f"Invalid assignment geometry for {uid}")
        if layer == "state":
            states.append(shape)
            continue
        rows = db.execute("""SELECT b.west, b.south, b.east, b.north FROM part_area p
                             JOIN part_bounds b ON b.part=p.part WHERE p.area_id=? ORDER BY p.part""", (uid,))
        for part, bounds in zip(shapely.get_parts(shape), rows, strict=True):
            exact = part.bounds
            # SQLite R*Tree stores outward-rounded single-precision bounds.
            if (bounds[0] > exact[0] or bounds[1] > exact[1] or bounds[2] < exact[2] or bounds[3] < exact[3]
                    or not all(math.isclose(a, b, rel_tol=2e-7, abs_tol=1e-12) for a, b in zip(exact, bounds))):
                raise ValueError(f"Spatial index differs from full component of {uid}")
    parts = [shapely.from_wkb(w) for w, in db.execute("SELECT wkb FROM footprint ORDER BY part")]
    footprint = shapely.MultiPolygon(parts)
    if geometry_issue(footprint) or not shapely.coverage_union_all(states).equals(footprint):
        raise ValueError("National footprint differs from the state assignment polygons")


def build(inputs, destination):
    lock = read_json(pilot.NATIONAL_LOCK)
    with new_directory(destination) as staging:
        with closing(sqlite3.connect(staging / "catalogue.sqlite3")) as db, db:
            db.execute("PRAGMA foreign_keys=ON")
            # A rowid table keeps the primary-key index compact even when individual
            # polygons occupy many SQLite overflow pages.
            db.executescript(pilot.AREA_SCHEMA + ";" + pilot.LINK_SCHEMA + INDEX_SCHEMA)
            states = []
            for state, counts in sorted(lock["expected_counts"].items()):
                local = {**lock, "expected_counts": {state: counts},
                         "reviewed_geometry_issues": {k: v for k, v in lock["reviewed_geometry_issues"].items()
                                                      if k.rsplit("-", 1)[1].startswith(state)},
                         "files": [f for f in lock["files"] if f["scope"] in ("us", state)]}
                areas = pilot.read_areas(inputs, local, national=True)
                links = pilot.county_links(areas, national=True)
                for area in areas.values():
                    if not area.issue:
                        area.geometry = assignment_geometry(area.geometry, state)
                pilot.insert_areas(db, areas, links)
                insert_bounds(db, areas)
                states.append(areas["us-state-" + state].geometry)
                print(f"Prepared jurisdiction {state} ({len(areas)} areas)", flush=True)
            if not shapely.coverage_is_valid(states):
                raise ValueError("National state coverage contains conflicting edges")
            footprint = shapely.coverage_union_all(states)
            if geometry_issue(footprint):
                raise ValueError("Incomplete national footprint")
            db.executemany("INSERT INTO footprint(wkb) VALUES (?)", (
                (shapely.to_wkb(part, byte_order=1),) for part in shapely.get_parts(footprint)))
            inventory = pilot.inventory(db, lock)
            inventory.update(format="us-national-inventory.v1", assignment_crs="EPSG:4326")
            write_json(staging / "inventory.json", inventory)
            write_json(staging / "sources.json", lock)
            for name, content in display.prepared_files(db, lock).items():
                (staging / name).write_bytes(content)
        return pilot.seal(staging, pilot.NATIONAL_FORMAT, pilot.release_files(pilot.NATIONAL_FORMAT))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("sources", type=Path)
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    print(build(args.sources, args.destination))
