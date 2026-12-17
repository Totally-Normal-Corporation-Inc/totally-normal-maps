"""Optional offline OpenStreetMap extract preparation. No network or serving dependencies."""
import hashlib
import json
from pathlib import Path
import re
import sqlite3
from tempfile import TemporaryDirectory

import osmium
from shapely import Point, from_wkb


# Keep the C++ prefilter broad enough to pass all of classify()'s candidates.
PATHS = ("cycleway", "path", "track", "footway")
RENTALS = {"boat_rental": "boat", "ski_rental": "ski", "bicycle_rental": "bike"}
GEAR = {"canoe", "kayak", "boat", "ski", "skis", "snowshoe", "snowshoes", "bicycle", "paddleboard"}
FILTER = [
    *(("highway", v) for v in PATHS),
    *(("amenity", v) for v in RENTALS),
    ("natural", "beach"), ("highway", "trailhead"), ("leisure", "park"),
    ("tourism", "viewpoint"), ("tourism", "camp_site"),
    ("service:bicycle:rental", "yes"), ("shop", "rental"),
]
BLOCKED = {"private", "no", "customers", "permit", "delivery", "agricultural",
           "forestry", "military", "destination", "use_sidepath", "dismount"}


def name(tags):
    return tags.get("name") or tags.get("name:en") or tags.get("name:fr") or ""


def restricted(tags, mode):
    return tags.get(mode) in BLOCKED or bool(tags.get(mode + ":conditional"))


def classify(tags, hiking_member=False):
    """One primary drawing layer per element. A mapping tag does not confirm public access."""
    if (restricted(tags, "access") or tags.get("informal") == "yes"
            or tags.get("construction") or tags.get("proposed")):
        return None
    way = tags.get("highway")
    if way in PATHS:
        # E.g. Manitoba's long Snoman trails are named highway=path ways.
        if (tags.get("area") == "yes" or tags.get("ice_road") == "yes"
                or tags.get("snowmobile") == "designated" or tags.get("atv") == "designated"
                or tags.get("motor_vehicle") in {"yes", "designated"}
                or tags.get("footway") in {"crossing", "sidewalk"}
                or tags.get("cycleway") in {"crossing", "sidewalk"}):
            return None
        if not restricted(tags, "bicycle"):
            if way == "cycleway":
                return "cycleway"
            if way in {"path", "footway"} and tags.get("bicycle") in {"designated", "official"}:
                return "designated"
        if not restricted(tags, "foot"):
            if hiking_member or tags.get("sac_scale"):
                return "hiking"
            if way == "path" and name(tags) and tags.get("foot") in {"yes", "designated", "official"}:
                return "walking"
        return None
    amenity = tags.get("amenity")
    if amenity == "bicycle_rental":
        if tags.get("bicycle_rental") in {"docking_station", "dropoff_point"}:
            return "station"
        if tags.get("bicycle_rental") != "shop" and tags.get("service:bicycle:rental") != "yes":
            return "bike_unspecified"
    if amenity in RENTALS:
        return RENTALS[amenity]
    if tags.get("service:bicycle:rental") == "yes":
        return "bike"
    if tags.get("shop") == "rental" and GEAR.intersection(tags.get("rental", "").split(";")):
        return "equipment"
    if way == "trailhead":
        return "trailhead"
    if name(tags):
        if tags.get("natural") == "beach":
            return "beach"
        if tags.get("leisure") == "park":
            return "park"
        if tags.get("tourism") in {"viewpoint", "camp_site"}:
            return tags["tourism"]
    return None


SCHEMA = """
CREATE TABLE IF NOT EXISTS sources(region TEXT PRIMARY KEY, stamp TEXT, sha256 TEXT, skipped INTEGER);
CREATE TABLE IF NOT EXISTS objects(
  id INTEGER PRIMARY KEY, region TEXT, kind TEXT, name TEXT, metres REAL, geom BLOB,
  tags TEXT, hiking_route INTEGER
);
CREATE VIRTUAL TABLE IF NOT EXISTS bounds USING rtree(id, west, east, south, north);
"""
LINES = {"cycleway", "designated", "hiking", "walking"}
FIELDS = ("name:en", "name:fr", "highway", "foot", "bicycle", "access", "surface", "sac_scale",
          "amenity", "rental", "bicycle_rental", "service:bicycle:rental", "seasonal", "fee",
          "mtb:scale", "mtb:scale:imba", "piste:type")


def import_extract(db, path, region, sha):
    # Only direct members. Never turn a gap in a relation into a straight line.
    routes = {}
    relations = osmium.FileProcessor(path, osmium.osm.RELATION).with_filter(
        osmium.filter.TagFilter(("route", "hiking"))
    )
    for relation in relations:
        if (relation.tags.get("type") == "route" and not restricted(relation.tags, "access")
                and not restricted(relation.tags, "foot")):
            for member in relation.members:
                if member.type == "w":
                    routes.setdefault(member.ref, relation.id)

    skipped = 0
    factory = osmium.geom.WKBFactory()
    with TemporaryDirectory() as tmp:
        # File-backed location index limits memory consumption on large northern extracts.
        records = (osmium.FileProcessor(path, osmium.osm.NODE | osmium.osm.WAY)
                   .with_locations(f"sparse_file_array,{tmp}/nodes")
                   .with_filter(osmium.filter.TagFilter(*FILTER)))
        stamp = records.header.get("osmosis_replication_timestamp")
        for obj in records:
            tags = obj.tags
            route = routes.get(obj.id) if obj.is_way() else None
            kind = classify(tags, route is not None)
            if not kind or (kind in LINES and not obj.is_way()):
                continue
            # OSM nodes and ways have independent ID spaces. Keep ways positive.
            key = obj.id if obj.is_way() else -obj.id
            metres = None
            if obj.is_way():
                try:
                    shape = from_wkb(factory.create_linestring(obj))
                except (osmium.InvalidLocationError, RuntimeError):
                    skipped += 1
                    continue
                if kind in LINES:
                    metres = osmium.geom.haversine_distance(obj.nodes)
                else:
                    # A point on the mapped perimeter, never a claimed entrance.
                    shape = shape.representative_point()
            else:
                shape = Point(obj.location.lon, obj.location.lat)
            props = {k: tags[k] for k in FIELDS if k in tags}
            result = db.execute("INSERT OR IGNORE INTO objects VALUES(?,?,?,?,?,?,?,?)",
                                (key, region, kind, name(tags), metres, shape.wkb,
                                 json.dumps(props, ensure_ascii=False), route))
            if result.rowcount:
                west, south, east, north = shape.bounds
                db.execute("INSERT INTO bounds VALUES(?,?,?,?,?)", (key, west, east, south, north))
        del records
    if not stamp:
        raise ValueError("Extract needs an osmosis_replication_timestamp")
    db.execute("INSERT INTO sources VALUES(?,?,?,?)", (region, stamp, sha, skipped))



def prepare(source: Path, digest: str, database: Path):
    if not re.fullmatch("[0-9a-f]{64}", digest):
        raise ValueError("Expected the SHA-256 of the Canadian PBF")
    with source.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
            raise ValueError("OSM source checksum mismatch")
    # Never reopen a previous run, even after an interrupted build.
    database.touch(exist_ok=False)
    db = sqlite3.connect(database)
    try:
        db.executescript(SCHEMA)
        with db:
            import_extract(db, source, "canada", digest)
    finally:
        db.close()
