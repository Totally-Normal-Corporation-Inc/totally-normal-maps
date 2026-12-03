"""Check the pilot contract examples against a verified real release, offline."""
import argparse
from pathlib import Path

from pyproj import Geod
import shapely

from totally_normal_maps.circle import circle_envelopes
from .pilot import open_readonly, verify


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


def check(directory):
    version = verify(directory)
    with open_readonly(directory / "catalogue.sqlite3") as db:
        rows = db.execute("SELECT layer, geoid, assignment_wkb FROM areas WHERE assignment_wkb IS NOT NULL")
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
    return version


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    print("Pilot examples passed for", check(parser.parse_args().directory))
