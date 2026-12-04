"""Read-only lookup indexes for the verified US pilot dataset."""
from collections import defaultdict
from threading import BoundedSemaphore
from typing import Literal

import shapely

from totally_normal_maps.catalogue import geometry_issue, read_json
from totally_normal_maps.circle import (Budget, CircleInput, CirclePredicate, CircleQuery, CircleUnavailable,
                                       circle_page, polygon_parts)
from .display import GROUP_ID
from .pilot import LAYERS, load_release, open_readonly


REVISION = 1


class PlaceQuery(CircleQuery):
    layer: Literal["census"] = "census"
    level: Literal["place"] = "place"


class PlaceCircle(PlaceQuery, CircleInput):
    """US place selection with the shared circle pagination bounds."""

    def query(self):
        return self.model_dump(exclude={"offset", "limit"})


class Incomplete(Exception):
    def __init__(self, reason, states=()):
        self.reason = reason
        self.states = sorted(states)
        super().__init__(reason)


class LayerIndex:
    def __init__(self, parts):
        self.ids = [uid for uid, _ in parts]
        self.tree = shapely.STRtree([shape for _, shape in parts])

    def at_point(self, point):
        return sorted({self.ids[i] for i in self.tree.query(point, predicate="intersects")})

    def in_circle(self, predicate):
        matches = set()
        for i in set(self.tree.query(predicate.boxes)[1]):
            uid = self.ids[i]
            if uid not in matches and predicate.intersects(self.tree.geometries[i]):
                matches.add(uid)
        return matches


class USLookup:
    def __init__(self, directory, expected_version):
        self.version, self.packages = load_release(directory, expected_version)
        self.area_levels = {}
        sources = read_json(directory / "sources.json")
        if sources["source_crs"] != "EPSG:4269":
            raise ValueError("Unexpected assignment CRS")
        # EPSG:1188 is numerically identity for geographic x/y in this pilot.
        parts = defaultdict(list)
        uncertain_states = set()
        with open_readonly(directory / "catalogue.sqlite3") as db:
            for uid, layer, fips, wkb, issue in db.execute(
                    "SELECT id, layer, statefp, assignment_wkb, unavailable_reason FROM areas ORDER BY id"):
                self.area_levels[uid] = layer
                if issue:
                    if layer != "place":
                        raise ValueError("Incomplete state or county assignment")
                    uncertain_states.add("us-state-" + fips)
                    continue
                shape = shapely.from_wkb(wkb)
                if geometry_issue(shape):
                    raise ValueError(f"Invalid assignment geometry for {uid}")
                parts[layer].extend((uid, part) for part in polygon_parts(shape))
        self.indexes = {layer: LayerIndex(parts[layer]) for layer in LAYERS}
        self.uncertain = LayerIndex([(uid, g) for uid, g in parts["state"] if uid in uncertain_states])
        # Dissolve internal state lines once. Only the exterior and holes delimit
        # coverage. A geodesic disk can cross internal borders freely.
        footprint = shapely.union_all([g for _, g in parts["state"]])
        self.footprints = shapely.STRtree(polygon_parts(footprint))
        shapely.prepare(self.footprints.geometries)
        self.slots = BoundedSemaphore(2)
        self.summary = {
            "country": "US", "dataset_version": self.version, "contract_revision": 1,
            "boundary_date": sources["boundary_date"], "source": sources["product"],
            "attribution": sources["attribution"], "layer": "census",
            "coverage_by_level": {layer: sorted(sources["expected_counts"]) for layer in LAYERS},
            "operations": {"point_lookup": 1, "place_circle": REVISION},
        }

        if self.packages:
            self.summary["operations"]["place_display_package"] = 1
            self.summary["display_group"] = {"id": GROUP_ID, "place_ids": sorted(self.packages.responses)}

    def point(self, longitude, latitude):
        point = shapely.Point(longitude, latitude)
        matches = {level: index.at_point(point) for level, index in self.indexes.items()}
        if not matches["state"]:
            raise Incomplete("outside_pilot_coverage")
        if affected := self.uncertain.at_point(point):
            raise Incomplete("uncertain_place_geometry", affected)
        return {"dataset_version": self.version, "representation_revision": 1, "matches": matches}

    def circle(self, request):
        if not self.slots.acquire(blocking=False):
            raise CircleUnavailable("circle_query_busy")
        try:
            predicate = CirclePredicate(request.longitude, request.latitude, request.radius_m, Budget())
            centers = self.footprints.query(predicate.point, predicate="intersects")
            # If the enclosing rectangle protrudes, test the actual ellipsoidal
            # disk against every ring of the component containing its center.
            for index in centers:
                part = self.footprints.geometries[index]
                if all(part.covers(b) for b in predicate.boxes) or not predicate.intersects_boundary(part):
                    break
            else:
                predicate.budget.check()
                raise Incomplete("outside_pilot_coverage")
            if affected := self.uncertain.in_circle(predicate):
                predicate.budget.check()
                raise Incomplete("uncertain_place_geometry", affected)
            matches = self.indexes["place"].in_circle(predicate)
            predicate.budget.check()
            return {
                "dataset_version": self.version, "representation_revision": REVISION,
                "coverage_complete": True, "query": request.query(),
                **circle_page(matches, request, "place"),
            }
        finally:
            self.slots.release()
