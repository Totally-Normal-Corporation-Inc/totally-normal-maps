"""Read-only lookup indexes for verified US releases."""
from collections import defaultdict
from contextlib import contextmanager, nullcontext
from functools import partial
from threading import BoundedSemaphore
from typing import Literal

import shapely

from totally_normal_maps.catalogue import geometry_issue, read_json
from totally_normal_maps.circle import (Budget, CircleInput, CircleIDsInput, CirclePredicate, CircleQuery, CircleUnavailable,
                                       circle_page, polygon_parts)
from totally_normal_maps.display_packages import file_signature
from .assignment_changes import comparison
from .catalogue import USCatalogue
from .display import GROUP_ID
from .pilot import LAYERS, NATIONAL_FORMAT, load_release, open_readonly


REVISION = 1


class PlaceQuery(CircleQuery):
    layer: Literal["census"] = "census"
    level: Literal["place"] = "place"


class PlaceCircle(PlaceQuery, CircleInput):
    """US place selection with the shared circle pagination bounds."""


class PlaceIDsCircle(PlaceQuery, CircleIDsInput):
    """The same coverage calculation with a larger ID-only page."""


class Incomplete(Exception):
    def __init__(self, reason, states=()):
        self.reason = reason
        self.states = sorted(states)
        super().__init__(reason)


class LayerIndex:
    def __init__(self, parts):
        self.ids = [uid for uid, _ in parts]
        self.tree = shapely.STRtree([shape for _, shape in parts])

    def at_point(self, point, connection=None):
        return sorted({self.ids[i] for i in self.tree.query(point, predicate="intersects")})

    def in_circle(self, predicate):
        matches = set()
        for i in set(self.tree.query(predicate.boxes)[1]):
            uid = self.ids[i]
            if uid not in matches and predicate.intersects(self.tree.geometries[i]):
                matches.add(uid)
        return matches


class DiskLayerIndex:
    """Use sealed part envelopes to read full geometry only for candidate areas."""

    def __init__(self, path, layer, signature):
        self.path, self.layer, self.signature = path, layer, signature

    def check_file(self):
        if file_signature(self.path) != self.signature:
            raise RuntimeError("National assignment catalogue changed after verification")

    def candidates(self, bounds, connection=None):
        # The verification pin belongs to one immutable file. Check after opening
        # the connection and after reading, even when the query finds no areas.
        with (open_readonly(self.path) if connection is None else nullcontext(connection)) as db:
            self.check_file()
            seen = set()
            for west, south, east, north in bounds:
                rows = db.execute("""
                    SELECT a.id, a.assignment_wkb FROM areas a WHERE a.layer=? AND a.id IN (
                        SELECT p.area_id FROM part_bounds b CROSS JOIN part_area p ON p.part=b.part
                        WHERE b.west<=? AND b.east>=? AND b.south<=? AND b.north>=?
                    )
                """, (self.layer, east, west, north, south))
                for uid, blob in rows:
                    if uid not in seen:
                        seen.add(uid)
                        yield uid, shapely.from_wkb(blob)
            self.check_file()

    def at_point(self, point, connection=None):
        return sorted(uid for uid, shape in self.candidates([point.bounds], connection) if shape.covers(point))

    def in_circle(self, predicate):
        hits = set()
        for uid, shape in self.candidates(predicate.envelopes):
            predicate.budget.check()
            for part in polygon_parts(shape):
                west, south, east, north = part.bounds
                if (any(west <= e and east >= w and south <= n and north >= s for w, s, e, n in predicate.envelopes)
                        and predicate.intersects(part)):
                    hits.add(uid)
                    break
        return hits


class USLookup:
    def __init__(self, directory, expected_version, *, root_path=""):
        path = directory / "catalogue.sqlite3"
        signature = file_signature(path)
        self.version, self.packages = load_release(directory, expected_version, root_path=root_path)
        sources = read_json(directory / "sources.json")
        if sources["source_crs"] != "EPSG:4269":
            raise ValueError("Unexpected assignment CRS")
        national = read_json(directory / "manifest.json")["format"] == NATIONAL_FORMAT
        parts = defaultdict(list)
        with open_readonly(path) as db:
            previous, changed = comparison(db, self.version)
            self.catalogue = USCatalogue(db, self.version, sources["boundary_date"], national, self.packages)
            issues = db.execute("SELECT DISTINCT statefp, layer FROM areas WHERE unavailable_reason IS NOT NULL").fetchall()
            if any(layer != "place" for _, layer in issues):
                raise ValueError("Incomplete state or county assignment")
            uncertain_states = {"us-state-" + state for state, _ in issues}
            query = "SELECT id, layer, assignment_wkb FROM areas WHERE assignment_wkb IS NOT NULL"
            if national:
                query += " AND layer='state'"
            for uid, layer, wkb in db.execute(query + " ORDER BY id"):
                shape = shapely.from_wkb(wkb)
                if geometry_issue(shape):
                    raise ValueError(f"Invalid assignment geometry for {uid}")
                parts[layer].extend((uid, part) for part in polygon_parts(shape))
            if national:
                footprint_parts = [shapely.from_wkb(blob) for blob, in db.execute("SELECT wkb FROM footprint ORDER BY part")]
            else:
                footprint_parts = polygon_parts(shapely.union_all([g for _, g in parts["state"]]))
        self.indexes = {layer: DiskLayerIndex(path, layer, signature) if national and layer != "state" else LayerIndex(parts[layer])
                        for layer in LAYERS}
        if national:
            self.indexes["place"].check_file()
        self.uncertain = LayerIndex([(uid, g) for uid, g in parts["state"] if uid in uncertain_states])
        self.footprints = shapely.STRtree(footprint_parts)
        shapely.prepare(self.footprints.geometries)
        self.slots = BoundedSemaphore(2)
        self.verify_slot = BoundedSemaphore(1)
        self.summary = {
            "country": "US", "dataset_version": self.version, "contract_revision": 1,
            "boundary_date": sources["boundary_date"], "source": sources["product"],
            "attribution": sources["attribution"], "layer": "census",
            "coverage_by_level": {layer: sorted(sources["expected_counts"]) for layer in LAYERS},
            "operations": {"point_lookup": 1, "lookup_verify": 1, "place_circle": REVISION, "area_catalogue": 1},
            "catalogue_version": self.catalogue.version,
            "previous_version": previous, "changed_states": changed,
            "links": {"areas": root_path + "/v1/areas"},
        }

        if national or self.packages:
            self.summary["operations"]["group_catalogue"] = 1
            self.summary["links"]["display_groups"] = root_path + "/v1/display-groups/"
        if national:
            self.summary["cbsa_source"] = self.catalogue.cbsa_source
            self.summary["area_counts_by_statefp"] = sources["expected_counts"]
        if self.packages:
            self.summary["operations"]["place_display_package"] = 1
            self.summary["display_group"] = {"id": GROUP_ID, "place_ids": sorted(self.packages.responses)}

    def is_ready(self):
        places = self.indexes["place"]
        if isinstance(places, DiskLayerIndex):
            try:
                places.check_file()
            except (OSError, RuntimeError):
                return False
        return True

    def _point_matches(self, longitude, latitude, levels, connection=None):
        point = shapely.Point(longitude, latitude)
        matches = {level: self.indexes[level].at_point(point, connection) for level in levels}
        if not matches["state"]:
            raise Incomplete("outside_pilot_coverage")
        if affected := self.uncertain.at_point(point):
            raise Incomplete("uncertain_place_geometry", affected)
        return matches

    def point(self, longitude, latitude):
        matches = self._point_matches(longitude, latitude, self.indexes)
        return {"dataset_version": self.version, "representation_revision": 1, "matches": matches}

    @contextmanager
    def assignment_reader(self):
        """Share a read-only place connection for one request or offline stream."""
        index = self.indexes["place"]
        source = open_readonly(index.path) if isinstance(index, DiskLayerIndex) else nullcontext()
        with source as db:
            yield partial(self._assignment, connection=db)

    def _assignment(self, longitude, latitude, *, connection):
        try:
            matches = self._point_matches(longitude, latitude, ("state", "place"), connection)
        except Incomplete as exc:
            return {"unresolved": exc.reason}
        if len(matches["state"]) != 1:
            return {"unresolved": "ambiguous_state"}
        state = matches["state"][0]
        places = [uid for uid in matches["place"] if self.catalogue.areas[uid]["state_id"] == state]
        return {"state": state, "place": places[0] if len(places) == 1 else None}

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
