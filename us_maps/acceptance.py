"""Check the pilot contract examples against a verified real release, offline."""
import argparse
from pathlib import Path
import hashlib
import math
import secrets

import numpy as np
from fastapi.testclient import TestClient

from pyproj import Geod
import shapely

from totally_normal_maps.circle import circle_envelopes
from totally_normal_maps.api import Settings
from .api import create_app
from totally_normal_maps.catalogue import read_json
from .pilot import NATIONAL_FORMAT, open_readonly, verify


# Public example points, longitude first. Expected place is absent outside a Census place.
POINTS = (
    (-77.05, 38.80, "51", "51510", "5101000"),
    (-77.04, 38.90, "11", "11001", "1150000"),
    (-76.90, 38.63, "24", "24017", "2481175"),
    (-76.87, 38.56, "24", "24017", None),
    (-78.38815, 37.31230, "51", "51049", "5127440"),
    (-78.39282, 37.29768, "51", "51147", "5127440"),
)
GROUP = ("1150000", "2407125", "2472450", "5101000", "5103000")


def check(directory, *, report=None):
    version = verify(directory)
    national = read_json(directory / "manifest.json")["format"] == NATIONAL_FORMAT
    with open_readonly(directory / "catalogue.sqlite3") as db:
        rows = db.execute("SELECT layer, geoid, assignment_wkb FROM areas WHERE assignment_wkb IS NOT NULL "
                          "AND statefp IN ('11','24','51')")
        shapes = [(layer, geoid, shapely.from_wkb(wkb)) for layer, geoid, wkb in rows]
        for x, y, state, county, place in POINTS:
            expected = {("state", state), ("county", county)}
            if place:
                expected.add(("place", place))
            point = shapely.Point(x, y)
            actual = {(layer, geoid) for layer, geoid, g in shapes if g.covers(point)}
            if actual != expected:
                raise ValueError(f"Point example at {x}, {y} differs: {actual}")
        for geoid in GROUP:
            areas = db.execute("""
                SELECT c.cbsafp FROM place_counties r JOIN areas c ON c.id=r.county_id
                WHERE r.place_id=?
            """, ("us-place-" + geoid,)).fetchall()
            if not areas or any(cbsa != "47900" for cbsa, in areas):
                raise ValueError(f"Missing metro evidence for {geoid}")
        expected = [("us-county-51049",), ("us-county-51147",)]
        if db.execute("SELECT county_id FROM place_counties WHERE place_id='us-place-5127440' ORDER BY county_id").fetchall() != expected:
            raise ValueError("Farmville county membership differs")
    footprint = shapely.union_all([g for layer, _, g in shapes if layer == "state"])
    envelopes = circle_envelopes(-76.76, 38.55, 80_000)
    if not all(footprint.covers(shapely.box(*bounds)) for bounds in envelopes):
        raise ValueError("Pilot footprint does not cover the Hughesville circle envelope")
    geod = Geod(ellps="WGS84")
    for x, y in [(-77.05, 38.80), (-77.04, 38.90)]:
        if geod.inv(-76.76, 38.55, x, y)[2] >= 80_000:
            raise ValueError("Cross-state witnesses must lie within the Hughesville circle")
    outside = shapely.Point(-77.30, 39.80)
    if footprint.covers(outside) or geod.inv(-77.30, 39.62, outside.x, outside.y)[2] >= 80_000:
        raise ValueError("Expected a point outside the footprint within the Carroll County circle")
    result = check_http(directory, version, shapes, national=national)
    if report is not None:
        report(result)
    return version


def reference_reach(shapes, longitude, latitude, radius):
    """Classify every full place independently, including polygons with holes.

    Sample every coordinate-linear edge at spacing <= step in degrees. At
    most half a step separates any edge point from a sample. The maximum
    principal WGS84 radius is below 6,400 km, bounding that distance in metres.
    Refine until an interior witness or a strict exclusion is established.
    """
    center = shapely.Point(longitude, latitude)
    geod = Geod(ellps="WGS84")
    ids = []
    for level, geoid, polygon in shapes:
        if level != "place":
            continue
        hit = polygon.covers(center)
        if not hit:
            for step in (0.04, 0.004, 0.0004, 0.00004, 0.000004):
                coords = shapely.get_coordinates(shapely.segmentize(polygon, step))
                _, _, distances = geod.inv(np.full(len(coords), longitude), np.full(len(coords), latitude),
                                           coords[:, 0], coords[:, 1])
                nearest = np.min(distances)
                if nearest < radius - 0.001:
                    hit = True
                    break
                if nearest - 6_400_000 * math.radians(step) / 2 > radius + 0.011:
                    break
            else:
                raise ValueError(f"Independent edge-distance result unresolved for {geoid}")
        if hit:
            ids.append("us-place-" + geoid)
    return sorted(ids)


def check_http(directory, version, shapes, *, national=False):
    body = {"longitude": -76.76, "latitude": 38.55, "radius_m": 80000, "limit": 50}
    expected = reference_reach(shapes, body["longitude"], body["latitude"], body["radius_m"])
    token = secrets.token_urlsafe(32)
    settings = Settings(dataset=directory, manifest_sha256=version, tokens={"acceptance": token},
                        allowed_hosts=("testserver",))
    with TestClient(create_app(settings)) as client:
        client.headers.update({"Authorization": "Bearer " + token, "If-Match": f'"{version}"'})
        summary = client.get("/v1/datasets/current/summary").raise_for_status().json()
        if summary["country"] != "US" or summary["dataset_version"] != version:
            raise ValueError("Unexpected US summary")
        for x, y, state, county, place in POINTS:
            result = client.post("/v1/lookup", json={"longitude": x, "latitude": y}).raise_for_status().json()
            if result["matches"] != {"state": ["us-state-" + state], "county": ["us-county-" + county],
                                     "place": ["us-place-" + place] if place else []}:
                raise ValueError("Point lookup differs from source example")
        actual = []
        pages = 0
        for offset in range(0, max(len(expected), 1), body["limit"]):
            r = client.post("/v1/lookup/circle", json={**body, "offset": offset}, headers={"If-Circle-Revision": "1"})
            page = r.raise_for_status().json()
            end = min(offset + body["limit"], len(expected))
            if (page["dataset_version"] != version or page["representation_revision"] != 1
                    or not page["coverage_complete"] or page["total"] != len(expected)
                    or page["offset"] != offset or page["limit"] != body["limit"]
                    or len(page["items"]) != end - offset
                    or page["next_offset"] != (end if end < len(expected) else None)):
                raise ValueError("Incomplete or inconsistent circle pagination")
            actual.extend(item["id"] for item in page["items"])
            pages += 1
        if actual != expected:
            raise ValueError("Paged results differ from independent place membership")
        carroll = {**body, "longitude": -77.30, "latitude": 39.62, "limit": 100}
        r = client.post("/v1/lookup/circle", json=carroll)
        if national:
            first = r.raise_for_status().json()
            ids = []
            for offset in range(0, first["total"], carroll["limit"]):
                page = first if offset == 0 else client.post(
                    "/v1/lookup/circle", json={**carroll, "offset": offset}).raise_for_status().json()
                if not page["coverage_complete"] or page["total"] != first["total"] or page["offset"] != offset:
                    raise ValueError("Incomplete Carroll County pagination")
                ids.extend(item["id"] for item in page["items"])
            states = {uid.removeprefix("us-place-")[:2] for uid in ids}
            if ids != sorted(set(ids)) or len(ids) != first["total"] or not {"24", "42"} <= states:
                raise ValueError("Carroll County circle must include Maryland and Pennsylvania")
            check_national_http(client, summary)
            r = client.post("/v1/lookup/circle", json={**body, "longitude": -83.04, "latitude": 42.33})
        if r.status_code != 409 or r.json().get("error") != "coverage_incomplete" or "items" in r.json():
            raise ValueError("Cross-border circle must fail before returning results")
    digest = hashlib.sha256(("\n".join(actual) + "\n").encode()).hexdigest()
    return f"{len(actual)} places across {pages} pages, place-ID SHA-256 {digest}"


def check_national_http(client, summary):
    counts = read_json(Path(__file__).with_name("tiger2026-national.json"))["expected_counts"]
    if summary.get("area_counts_by_statefp") != counts:
        raise ValueError("National summary differs from reviewed layer counts")
    expected = set(counts)
    if len(expected) != 51 or summary["coverage_by_level"] != {k: sorted(expected) for k in ("state", "county", "place")}:
        raise ValueError("Incorrect national coverage inventory")
    descriptors = [client.get(f"/v1/areas/us-place-{geoid}/display-package").raise_for_status().json()
                   for geoid in ("1150000", "5101000")]
    first, second = descriptors
    reference = first["geometry"]
    if (reference != second["geometry"] or first["viewport_bbox"] == second["viewport_bbox"]
            or reference["feature_count"] != 5):
        raise ValueError("DC and Alexandria must share geometry and have distinct focus bounds")
    body = client.get(reference["path"], headers={"Accept-Encoding": "gzip"}).raise_for_status().content
    if len(body) != reference["decoded_bytes"] or hashlib.sha256(body).hexdigest() != reference["sha256"]:
        raise ValueError("National display delivery failed integrity verification")
    points = (
        (-72.501, 42.454, "25011", None),           # Leverett town, outside any Census place
        (-72.675, 41.764, "09110", "0937000"),     # Hartford, Capitol Planning Region
        (-107.5, 43.1, "56025", None),             # Unincorporated Wyoming
        (-176.64, 51.88, "02016", "0200065"),      # Adak
        (173.186, 52.82, "02016", None),           # Attu, same county across the dateline
        (-157.855, 21.307, "15003", "1571550"),    # Urban Honolulu CDP
    )
    for x, y, county, place in points:
        match = client.post("/v1/lookup", json={"longitude": x, "latitude": y}).raise_for_status().json()["matches"]
        if match != {"state": ["us-state-" + county[:2]], "county": ["us-county-" + county],
                     "place": ["us-place-" + place] if place else []}:
            raise ValueError(f"Incorrect national assignment for reference in {county}")
    for x, y, radius, codes in ((-176.64, 51.88, 1000, ["us-place-0200065"]),
                                (173.186, 52.82, 1000, ["us-place-0204670"])):
        page = client.post("/v1/lookup/circle", json={"longitude": x, "latitude": y, "radius_m": radius})
        if [r["id"] for r in page.raise_for_status().json()["items"]] != codes:
            raise ValueError("Incorrect Aleutian island reach")
    for x, y in ((179.72, 51.95), (-66.11, 18.46), (-170.7, -14.3), (144.75, 13.47),
                 (145.75, 15.2), (-64.93, 18.34)):
        r = client.post("/v1/lookup/circle", json={"longitude": x, "latitude": y, "radius_m": 80000})
        if r.status_code != 409 or r.json()["reason"] != "outside_pilot_coverage" or "items" in r.json():
            raise ValueError("Expected explicit failure outside the supported US footprint")


def check_catalogues(directory):
    """Walk both national catalogues over mounted HTTP and reconcile every membership with SQLite."""
    from collections import Counter, defaultdict

    version = verify(directory)
    if read_json(directory / "manifest.json")["format"] != NATIONAL_FORMAT:
        raise ValueError("Catalogue acceptance requires the national release")
    with open_readonly(directory / "catalogue.sqlite3") as db:
        places = dict(db.execute("SELECT id, name FROM areas WHERE layer='place'"))
        counties = defaultdict(set)
        members = defaultdict(set)
        for uid, cbsa in db.execute("SELECT id,cbsafp FROM areas WHERE layer='county' AND cbsafp IS NOT NULL"):
            counties["us-cbsa-" + cbsa].add(uid)
        for cbsa, place in db.execute("""SELECT c.cbsafp, r.place_id FROM place_counties r
                                        JOIN areas c ON c.id=r.county_id WHERE c.cbsafp IS NOT NULL"""):
            members["us-cbsa-" + cbsa].add(place)

    token = secrets.token_urlsafe(32)
    settings = Settings(dataset=directory, manifest_sha256=version, tokens={"acceptance": token},
                        allowed_hosts=("testserver",))
    with TestClient(create_app(settings, root_path="/us")) as client:
        client.headers.update({"Authorization": "Bearer " + token, "If-Match": f'"{version}"'})
        summary = client.get("/us/v1/datasets/current/summary").raise_for_status().json()
        client.headers["If-Catalogue-Version"] = summary["catalogue_version"]

        def records(link, **params):
            offset = 0
            while offset is not None:
                r = client.get(summary["links"][link], params={**params, "offset": offset}).raise_for_status()
                page = r.json()
                if (page["offset"] != offset or page["dataset_version"] != version or len(r.content) > 256 * 1024
                        or page["catalogue_version"] != summary["catalogue_version"]):
                    raise ValueError("Inconsistent catalogue page")
                yield from page["items"]
                end = offset + len(page["items"])
                offset = page["next_offset"]
                if (offset != (end if end < page["total"] else None)
                        or (offset is not None and not page["items"])):
                    raise ValueError("Incomplete catalogue pagination")

        places_url = summary["links"]["areas"]
        portland = client.get(places_url, params={"level": "place", "q": "Portland", "parent_id": "us-state-41"})
        city, = [r for r in portland.raise_for_status().json()["items"] if r["name"] == "Portland"]
        metros = client.get(summary["links"]["display_groups"], params={"kind": "metropolitan", "q": "Portland"})
        group, = [g for g in metros.raise_for_status().json()["items"] if g["id"] == "us-cbsa-38900"]
        if (city["id"] != "us-place-4159000" or city["id"] not in group["place_ids"]
                or group["id"] not in city["cbsa_ids"] or group["state_ids"] != ["us-state-41", "us-state-53"]):
            raise ValueError("Portland place search and cross-state metro disagree")
        kinds = Counter()
        for place in records("areas", level="place", limit=500):
            if places.pop(place["id"]) != place["name"]:
                raise ValueError("Incorrect place name")
            kinds[place["kind"]] += 1
        if places:
            raise ValueError("Missing places in HTTP catalogue")
        for group in records("display_groups", limit=25):
            uid = group["id"]
            kinds[group["kind"]] += 1
            if group["kind"] == "curated":
                if sorted("us-place-" + p for p in GROUP) != group["place_ids"]:
                    raise ValueError("Incorrect curated display roster")
                continue
            if (sorted(counties.pop(uid)) != group["county_ids"]
                    or sorted(members.pop(uid, set())) != group["place_ids"]):
                raise ValueError(f"Incorrect county or place membership for {uid}")
        if counties or members:
            raise ValueError("Missing CBSA records in HTTP catalogue")
        return {"dataset_version": version, "catalogue_version": summary["catalogue_version"], **kinds}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--catalogues", action="store_true", help="Reconcile all national places and groups via HTTP")
    args = parser.parse_args()
    if args.catalogues:
        print(check_catalogues(args.directory))
    else:
        print("US release examples passed for", check(args.directory, report=print))
