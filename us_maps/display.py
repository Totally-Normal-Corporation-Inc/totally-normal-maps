"""Offline DC-area display geometry and the small read-only selection index."""
import gzip
import hashlib
import json
from typing import Literal

import numpy as np
from pydantic import BaseModel, Field
from pyproj import Transformer
import shapely
from shapely.geometry import mapping

from totally_normal_maps import display_packages as packages
from totally_normal_maps.population import encoded


GROUP_ID = "us-display-dc-core"
MEMBERS = ("us-place-1150000", "us-place-2407125", "us-place-2472450", "us-place-5101000", "us-place-5103000")
CBSA = "47900"
TOLERANCE_M = 15
BASE = "dc-core.json"
IDENTITY = "dc-core.geojson"
GZIP = "dc-core.geojson.gz"
LIMITS = {BASE: packages.MAX_DESCRIPTOR_BYTES, IDENTITY: packages.MAX_GEOMETRY_BYTES, GZIP: packages.MAX_TRANSFER_BYTES}


class Member(BaseModel):
    id: str
    kind: Literal["incorporated_place", "census_designated_place"]
    parent_id: str
    county_ids: list[str]
    bbox: list[float]


class BaseDisplay(BaseModel):
    contract: Literal["us-place-display-package.v1"] = "us-place-display-package.v1"
    representation_revision: Literal[1] = 1
    layer: Literal["census"] = "census"
    bundle_id: str
    bundle_kind: Literal["agglomeration"] = "agglomeration"
    status: Literal["ready"] = "ready"
    grouping_basis: Literal["curated_places_in_cbsa"] = "curated_places_in_cbsa"
    cbsa: str
    areas: list[Member]
    bundle_bbox: list[float]
    geometry: packages.Geometry
    attribution: str
    source_url: str
    boundary_date: str
    modifications: str


class ServedGeometry(packages.Geometry):
    path: str = Field(pattern=r"^(/us)?/v1/display-packages/[0-9a-f]{64}\.geojson$")


class Descriptor(BaseDisplay):
    geometry: ServedGeometry
    dataset_version: str
    requested_area_id: str
    viewport_basis: Literal["root_display"] = "root_display"
    viewport_bbox: list[float]


def roster(db):
    members = []
    for uid in MEMBERS:
        row = db.execute("SELECT kind, browse_parent_id, unavailable_reason FROM areas WHERE id=? AND layer='place'",
                         (uid,)).fetchone()
        if row is None or row[2] is not None:
            raise ValueError(f"Missing or unqualified display group member: {uid}")
        counties = db.execute("""
            SELECT county_id, c.cbsafp FROM place_counties r JOIN areas c ON c.id=r.county_id
            WHERE place_id=? ORDER BY county_id
        """, (uid,)).fetchall()
        if not counties or any(code != CBSA for _, code in counties):
            raise ValueError(f"Unverified metro membership for {uid}")
        members.append({"id": uid, "kind": row[0], "parent_id": row[1], "county_ids": [c for c, _ in counties]})
    return members


def ring_counts(shape):
    return sorted(len(part.interiors) for part in shapely.get_parts(shape))


def display_shapes(db, members):
    native = [shapely.from_wkb(db.execute("SELECT assignment_wkb FROM areas WHERE id=?", (r["id"],)).fetchone()[0])
              for r in members]
    forward = Transformer.from_crs(4269, 26918, always_xy=True)
    inverse = Transformer.from_crs(26918, 4269, always_xy=True)
    projected = shapely.transform(native, forward.transform, interleaved=False)
    if not shapely.coverage_is_valid(projected):
        raise ValueError("Group polygons do not form a valid input coverage")
    reduced = shapely.coverage_simplify(projected, TOLERANCE_M)
    geographic = shapely.transform(reduced, inverse.transform, interleaved=False)
    # Geographic x/y equals WGS84 under the pilot's reviewed EPSG:1188 operation.
    result = shapely.transform(geographic, lambda points: np.round(points, 6))
    if not shapely.coverage_is_valid(result) or any(ring_counts(a) != ring_counts(b) for a, b in zip(native, result)):
        raise ValueError("Display preparation changed polygon coverage, parts or holes")
    return [mapping(shape) for shape in result]


def base_record(members, boxes, bbox, reference, sources):
    return BaseDisplay(bundle_id=GROUP_ID, cbsa=CBSA, areas=[{**r, "bbox": b} for r, b in zip(members, boxes, strict=True)],
                       bundle_bbox=bbox, geometry=reference, attribution=sources["attribution"],
                       source_url=sources["documentation"], boundary_date=sources["boundary_date"],
                       modifications=f"Group polygons simplified together in NAD83 / UTM zone 18N at {TOLERANCE_M} m tolerance and rounded to six decimal places. Display only.").model_dump()


def prepared_files(db, sources):
    members = roster(db)
    shapes = display_shapes(db, members)
    body, compressed, bbox, vertices = packages.encode_display_geometry(GROUP_ID, zip(MEMBERS, shapes, strict=True))
    reference = packages.geometry_reference(body, compressed, len(members), vertices)
    boxes = [feature["bbox"] for feature in json.loads(body)["features"]]
    return {BASE: encoded(base_record(members, boxes, bbox, reference, sources)), IDENTITY: body, GZIP: compressed}


class DisplayIndex:
    """Verify the sealed files once; keep only descriptors and file signatures."""
    def __init__(self, directory, db, sources, files, version, *, root_path=""):
        members = roster(db)
        body = (directory / IDENTITY).read_bytes()
        with gzip.open(directory / GZIP, "rb") as stream:
            if stream.read(packages.MAX_GEOMETRY_BYTES + 1) != body:
                raise ValueError("Display encoding mismatch")
        artifact = json.loads(body)
        features = artifact["features"]
        if [f["id"] for f in features] != list(MEMBERS):
            raise ValueError("Display artifact differs from the curated roster")
        boxes, vertices = [], 0
        for feature in features:
            count, bbox = packages.polygon_stats(feature["geometry"])
            packages.bound(count, packages.MAX_FEATURE_VERTICES, "feature_vertices")
            if feature != {"type": "Feature", "id": feature["id"], "properties": {}, "bbox": bbox,
                           "geometry": feature["geometry"]}:
                raise ValueError("Invalid display feature")
            boxes.append(bbox)
            vertices += count
        bbox = packages.union_bbox(boxes)
        if body != encoded({"contract": packages.GEOMETRY_CONTRACT, "purpose": "display_only", "type": "FeatureCollection",
                            "bundle_id": GROUP_ID, "bbox": bbox, "features": features}):
            raise ValueError("Invalid display geometry envelope")
        compressed = (directory / GZIP).read_bytes()
        reference = packages.geometry_reference(body, compressed, len(features), vertices)
        base = base_record(members, boxes, bbox, reference, sources)
        if (directory / BASE).read_bytes() != encoded(base):
            raise ValueError("Display descriptor differs from its catalogue or geometry")
        # Bind the public path only after verifying the sealed base descriptor.
        base["geometry"] = {**reference, "path": root_path + reference["path"]}
        self.responses = {}
        for member in base["areas"]:
            uid = member["id"]
            descriptor = Descriptor(**base, dataset_version=version, requested_area_id=uid, viewport_bbox=member["bbox"])
            raw = encoded(descriptor.model_dump())
            packages.bound(len(raw), packages.MAX_DESCRIPTOR_BYTES, "descriptor_bytes")
            self.responses[uid] = raw, '"' + hashlib.sha256(raw).hexdigest() + '"'
        self.artifacts = {reference["sha256"]: {
            encoding: (directory / name, {**files[name], "stat": packages.file_signature(directory / name)})
            for encoding, name in (("identity", IDENTITY), ("gzip", GZIP))}}

    def artifact(self, digest, encoding):
        return packages.verified_artifact(self.artifacts, digest, encoding)
