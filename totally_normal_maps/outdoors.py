"""Build an independent, immutable Canada outdoor display release."""
import argparse
from collections import Counter
from datetime import datetime
import gzip
import hashlib
import json
import math
from pathlib import Path
import re
import sqlite3
from tempfile import TemporaryDirectory

from shapely import box, from_wkb, get_parts, to_geojson
from shapely.geometry import MultiLineString

ZOOM = 12
N = 2 ** ZOOM
LINES = {"cycleway": "cycling", "designated": "cycling", "walking": "trails", "hiking": "trails"}
POINTS = {"beach", "park", "trailhead", "camp_site", "viewpoint", "boat", "bike", "ski",
          "equipment", "bike_unspecified", "station"}
MAX_TILE = 2 * 1024 * 1024
MAX_INDEX = 8 * 1024 * 1024
MAX_CANDIDATES = 64 * 1024 * 1024
CREDIT = {"text": "© OpenStreetMap contributors", "url": "https://www.openstreetmap.org/copyright",
          "license": "ODbL-1.0", "source": "Geofabrik Canada", "changes": "Filtered and clipped for display"}


def encode(data):
    return json.dumps(data, ensure_ascii=False, sort_keys=True, allow_nan=False, separators=(",", ":")).encode()


def sha(body):
    return hashlib.sha256(body).hexdigest()


def tile(lon, lat):
    return (math.floor((lon + 180) * N / 360),
            math.floor((1 - math.asinh(math.tan(math.radians(lat))) / math.pi) * N / 2))


def latitude(y):
    return math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * y / N))))


def clip(shape, extent):
    parts = [g for g in get_parts(shape.intersection(extent)) if g.geom_type == "LineString" and g.length]
    if not parts:
        return None
    return parts[0] if len(parts) == 1 else MultiLineString(parts)


def export(db, root):
    sources = [dict(row) for row in db.execute("SELECT region,stamp,sha256,skipped FROM sources ORDER BY region")]
    if not sources or any(not s["stamp"] or datetime.fromisoformat(s["stamp"]).tzinfo is None
                          or not re.fullmatch("[a-f0-9]{64}", s["sha256"]) for s in sources):
        raise ValueError("Missing source provenance")
    # Buffer only cell coordinates in the grid. Include every crossed cell, even for long
    # ways whose two endpoints both fall outside the visible tile.
    cells = set()
    counts = Counter()
    points = root / "candidates.ndjson"
    with points.open("xb") as output:
        for row in db.execute("SELECT id,kind,name,tags,geom FROM objects ORDER BY id"):
            kind, key = row["kind"], row["id"]
            shape = from_wkb(row["geom"])
            if not key or shape.is_empty or not shape.is_valid or shape.bounds[1] < -85 or shape.bounds[3] > 85:
                raise ValueError("Invalid outdoor geometry")
            counts[kind] += 1
            if kind in LINES:
                if key < 0 or shape.geom_type != "LineString":
                    raise ValueError("Expected a way")
                w, s, e, n = shape.bounds
                x, y = tile(w, n)
                x2, y2 = tile(e, s)
                if not (0 <= x <= x2 < N and 0 <= y <= y2 < N) or (x2-x+1)*(y2-y+1) > 10000:
                    raise ValueError("Unsupported way bounds")
                cells.update((i, j) for i in range(x, x2+1) for j in range(y, y2+1))
            elif kind in POINTS and shape.geom_type == "Point":
                tags = json.loads(row["tags"])
                point = {"source_id": f"{'node' if key < 0 else 'way'}/{abs(key)}",
                         "lat": shape.y, "lon": shape.x, "kind": kind, "name": row["name"],
                         "names": {k[5:]: v for k, v in tags.items() if k in ("name:en", "name:fr")}}
                output.write(encode(point) + b"\n")
            else:
                raise ValueError("Unknown candidate type")
    index = []
    for x, y in sorted(cells):
        w, s, e, n = x*360/N-180, latitude(y+1), (x+1)*360/N-180, latitude(y)
        extent = box(w, s, e, n)
        features, totals = [], Counter()
        rows = db.execute("""
            SELECT id,kind,name,tags,geom,hiking_route FROM bounds JOIN objects USING(id)
              WHERE west<=? AND east>=? AND south<=? AND north>=? ORDER BY id
        """, (e, w, n, s))
        for row in rows:
            layer = LINES.get(row["kind"])
            if not layer:
                continue
            part = clip(from_wkb(row["geom"]), extent)
            if part is None:
                continue
            totals[layer] += 1
            props = dict(json.loads(row["tags"]), layer=layer, kind=row["kind"],
                         name=row["name"], hiking_route=row["hiking_route"])
            features.append({"type": "Feature", "id": f"way/{row['id']}", "properties": props,
                             "geometry": json.loads(to_geojson(part))})
        if features:
            body = encode({"type": "FeatureCollection", "features": features})
            if len(body) > MAX_TILE:
                raise ValueError("Tile exceeded size limit")
            path = root / "tiles" / str(ZOOM) / str(x) / f"{y}.geojson.gz"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(gzip.compress(body, compresslevel=6, mtime=0))
            index.append([x, y, totals["cycling"], totals["trails"], sha(body)])
    body = encode(index)
    if not index or len(body) > MAX_INDEX or not 0 < points.stat().st_size <= MAX_CANDIDATES:
        raise ValueError("Empty or oversized release")
    (root / "index.json").write_bytes(body)
    with points.open("rb") as stream:
        candidates = hashlib.file_digest(stream, "sha256").hexdigest()
    manifest = encode({"schema": "outdoors.ca.v1", "zoom": ZOOM, "sources": sources,
                       "attribution": CREDIT, "counts": dict(counts), "tiles": len(index),
                       "index_sha256": sha(body), "candidates_sha256": candidates,
                       "candidates": sum(counts[k] for k in POINTS)})
    if len(manifest) > 65536:
        raise ValueError("Manifest exceeded size limit")
    (root / "manifest.json").write_bytes(manifest)
    return sha(manifest)


def build(database, destination):
    destination = Path(destination)
    destination.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=destination) as tmp:
        root = Path(tmp) / "release"
        root.mkdir()
        db = sqlite3.connect(Path(database).resolve().as_uri() + "?mode=ro", uri=True)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA trusted_schema=OFF")
            digest = export(db, root)
        finally:
            db.close()
        target = destination / digest
        if target.exists():
            raise FileExistsError(target)
        root.rename(target)
    return digest


def download_canada(path, digest):
    """Explicit operator action. No remote location supplied through an API."""
    from .__main__ import download
    if not re.fullmatch("[0-9a-f]{64}", digest):
        raise ValueError("Expected a source SHA-256")
    download(path, manifest={
        "url": "https://download.geofabrik.de/north-america/canada-latest.osm.pbf",
        "sha256": digest,
    }, max_bytes=16 << 30, max_seconds=14400)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--pbf", type=Path)
    source.add_argument("--download", type=Path, help="Save a pinned Geofabrik Canada PBF here before building")
    source.add_argument("--prepared", type=Path, help="Trusted local builder SQLite snapshot")
    parser.add_argument("--sha256", help="Required for --pbf or --download")
    args = parser.parse_args()
    if args.pbf or args.download:
        if not args.sha256:
            parser.error("PBF input requires --sha256")
        from .outdoor_osm import prepare
        if args.download:
            download_canada(args.download, args.sha256)
        with TemporaryDirectory() as folder:
            database = Path(folder) / "outdoors.sqlite"
            prepare(args.pbf or args.download, args.sha256, database)
            print(build(database, args.output))
    else:
        print(build(args.prepared, args.output))


if __name__ == "__main__":
    main()
