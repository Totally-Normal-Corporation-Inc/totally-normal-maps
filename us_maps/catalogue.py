"""Read-only discovery metadata for the US release. No assignment shapes are loaded here."""
from collections import defaultdict
import hashlib
import json
from pathlib import Path
from typing import Generic, Literal, TypeVar

from pydantic import BaseModel

from totally_normal_maps.area_search import NameIndex, normalize
from totally_normal_maps.display_packages import PackageError
from totally_normal_maps.population import digest, encoded
from .display import GROUP_ID

Level = Literal["state", "county", "place"]
GroupKind = Literal["metropolitan", "micropolitan", "curated"]
T = TypeVar("T")
PAGE_BYTES = 256 * 1024

# State FIPS codes are stable across the supported Census editions.
POSTAL = dict(pair.split(':') for pair in """
01:AL 02:AK 04:AZ 05:AR 06:CA 08:CO 09:CT 10:DE 11:DC 12:FL 13:GA 15:HI
16:ID 17:IL 18:IN 19:IA 20:KS 21:KY 22:LA 23:ME 24:MD 25:MA 26:MI 27:MN
28:MS 29:MO 30:MT 31:NE 32:NV 33:NH 34:NJ 35:NM 36:NY 37:NC 38:ND 39:OH
40:OK 41:OR 42:PA 44:RI 45:SC 46:SD 47:TN 48:TX 49:UT 50:VT 51:VA 53:WA
54:WV 55:WI 56:WY
""".split())


class Area(BaseModel):
    id: str
    level: Level
    kind: str
    name: str
    name_with_type: str
    parent_id: str | None
    state_id: str
    state_name: str
    county_ids: list[str]
    cbsa_ids: list[str]
    unavailable_reason: str | None
    display_package_available: bool


class GroupMap(BaseModel):
    status: Literal["ready", "unsupported"]
    reason: Literal["package_not_built"] | None
    anchor_id: str | None
    bbox: list[float] | None


class Group(BaseModel):
    id: str
    kind: GroupKind
    name: str
    state_ids: list[str]
    county_ids: list[str]
    place_ids: list[str]
    map: GroupMap


class CataloguePage(BaseModel, Generic[T]):
    dataset_version: str
    catalogue_version: str
    offset: int
    limit: int
    total: int
    next_offset: int | None
    items: list[T]


class AreaDetail(BaseModel):
    dataset_version: str
    catalogue_version: str
    area: Area


def cbsa_names(boundary_date):
    source = Path(__file__).with_name("cbsa-2026.json")
    ref = json.loads(source.read_bytes())
    raw = source.with_suffix(".tsv").read_bytes()
    if boundary_date != ref["boundary_date"] or hashlib.sha256(raw).hexdigest() != ref["inventory_sha256"]:
        raise ValueError("US CBSA names differ from the reviewed vintage or inventory")
    names = {}
    for line in raw.decode().splitlines():
        code, kind, name = line.split("\t")
        names[code] = (kind, name)
    return names, {k: ref[k] for k in ("source", "url", "boundary_date")}


class USCatalogue:
    def __init__(self, db, version, boundary_date, national, packages):
        self.dataset_version = version
        names, self.cbsa_source = cbsa_names(boundary_date) if national else ({}, None)
        counties = defaultdict(list)
        for place, county in db.execute("SELECT place_id,county_id FROM place_counties ORDER BY place_id,county_id"):
            counties[place].append(county)
        group_counties = defaultdict(list)
        county_group = {}
        self.areas = {}
        self.area_search = {}
        for uid, level, kind, name, full, state, parent, cbsa, reason in db.execute("""
            SELECT id,layer,kind,name,name_with_type,statefp,browse_parent_id,cbsafp,unavailable_reason
            FROM areas ORDER BY id
        """):
            if national and level == "county" and cbsa:
                if cbsa not in names:
                    raise ValueError(f"Missing Census CBSA name for county {uid}")
                county_group[uid] = "us-cbsa-" + cbsa
                group_counties[cbsa].append(uid)
            self.areas[uid] = dict(id=uid, level=level, kind=kind, name=name, name_with_type=full,
                                   state_id="us-state-" + state, parent_id=parent, unavailable_reason=reason,
                                   county_ids=counties.get(uid, []), cbsa_ids=[],
                                   display_package_available=bool(packages and uid in packages.responses))
            self.area_search[uid] = normalize(" ".join((uid, name, full)))
        group_places = defaultdict(list)
        for area in self.areas.values():
            uid = area["id"]
            area["state_name"] = self.areas[area["state_id"]]["name"]
            if uid in county_group:
                area["cbsa_ids"] = [county_group[uid]]
            if area["level"] == "place":
                area["cbsa_ids"] = sorted({county_group[c] for c in area["county_ids"] if c in county_group})
                for group in area["cbsa_ids"]:
                    group_places[group].append(uid)

        self.name_index = NameIndex(self.areas, {
            uid: (area["name"], POSTAL.get(uid.removeprefix("us-state-")))
            for uid, area in self.areas.items() if area["level"] == "state"
        })
        self.groups = {}
        for code, members in group_counties.items():
            uid = "us-cbsa-" + code
            kind, name = names[code]
            self.groups[uid] = self.group(uid, kind, name, members, group_places[uid])
        if packages:
            places = sorted(packages.responses)
            members = sorted({c for p in places for c in counties[p]})
            anchor = places[0]
            bounds = json.loads(packages.responses[anchor][0])["bundle_bbox"]
            self.groups[GROUP_ID] = self.group(GROUP_ID, "curated", "Washington, DC core", members, places,
                                               anchor=anchor, bounds=bounds)
        self.group_search = {uid: normalize(g["name"] + " " + uid) for uid, g in self.groups.items()}
        self.area_order = sorted(self.areas, key=lambda u: (normalize(self.areas[u]["name"]), u))
        self.group_order = sorted(self.groups, key=lambda u: (normalize(self.groups[u]["name"]), u))
        # The dataset pins every source area and relationship. Also bind the effective group records.
        self.version = digest({"dataset_version": version, "revision": 1, "groups": self.groups})

    def group(self, uid, kind, name, counties, places, anchor=None, bounds=None):
        return dict(id=uid, kind=kind, name=name, county_ids=counties, place_ids=places,
                    state_ids=sorted({self.areas[c]["state_id"] for c in counties}),
                    map=dict(status="ready" if anchor else "unsupported", reason=None if anchor else "package_not_built",
                             anchor_id=anchor, bbox=bounds))

    def area(self, uid):
        if uid not in self.areas:
            raise PackageError(404, "unknown_area")
        return self.areas[uid]

    def area_ids(self, query, level, kind, parent, within):
        if parent:
            self.area(parent)
        members = None
        if within in self.groups:
            group = self.groups[within]
            members = set(group["place_ids"])
            if group["kind"] != "curated":
                members.update(group["county_ids"])
        elif within:
            self.area(within)
        # Validate the scope even if ranked search can skip reading candidates.
        return self._matching_area_ids(normalize(query or "").strip(), level, kind, parent, within, members)

    def _matching_area_ids(self, term, level, kind, parent, within, members):
        for uid in self.area_order:
            a = self.areas[uid]
            if (level and a["level"] != level) or (kind and a["kind"] != kind):
                continue
            if (parent and a["parent_id"] != parent) or term not in self.area_search[uid]:
                continue
            if members is not None:
                if uid not in members:
                    continue
            elif within and a["parent_id"] != within and within not in a["county_ids"]:
                continue
            yield uid

    def group_ids(self, query, kind, state):
        if state and self.area(state)["level"] != "state":
            raise PackageError(422, "unsupported_root")
        term = normalize(query or "").strip()
        return (uid for uid in self.group_order if term in self.group_search[uid]
                and (not kind or self.groups[uid]["kind"] == kind)
                and (not state or state in self.groups[uid]["state_ids"]))

    def page(self, records, matching, offset, limit):
        ids = list(matching)
        items = [records[uid] for uid in ids[offset:offset + limit]]
        while True:
            end = offset + len(items)
            body = encoded(dict(dataset_version=self.dataset_version, catalogue_version=self.version,
                                offset=offset, limit=limit, total=len(ids), next_offset=end if end < len(ids) else None,
                                items=items))
            if len(body) <= PAGE_BYTES:
                return body
            if len(items) < 2:
                raise PackageError(503, "catalogue_record_too_large")
            items = items[:len(items) // 2]
