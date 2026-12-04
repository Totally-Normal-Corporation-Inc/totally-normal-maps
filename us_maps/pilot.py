"""Build and verify the local US pilot release from five pinned TIGER archives."""
import argparse
from collections import Counter, defaultdict
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
import re
import shutil
import sqlite3

from pyogrio.raw import read
import shapely

from totally_normal_maps.catalogue import geometry_issue, new_directory, read_json, sha256, write_json
from . import display


SOURCE_LOCK = Path(__file__).with_name("tiger2026.json")
FILES = ("catalogue.sqlite3", "inventory.json", "sources.json")
LAYERS = {"state": 2, "county": 5, "place": 7}
RELEASE_FORMAT = "us-pilot-release.v1"
DISPLAY_FORMAT = "us-pilot-release.v2"
NATIONAL_FORMAT = "us-national-release.v1"
NATIONAL_LOCK = SOURCE_LOCK.with_name("tiger2026-national.json")


@dataclass
class Area:
    id: str
    layer: str
    kind: str
    fields: dict
    geometry: shapely.Geometry | None
    issue: str | None = None


def kind_for(layer, fields, *, national=False):
    state = fields["STATEFP"]
    if layer == "state" and fields["MTFCC"] == "G4000":
        return "federal_district" if state == "11" else "state"
    if layer == "county" and fields["MTFCC"] == "G4020":
        if national:
            if fields["CLASSFP"] == "C7":
                return "independent_city"
            if fields["CLASSFP"] not in {"H1", "H4", "H5", "H6"}:
                raise ValueError(f"Unexpected county class {fields['CLASSFP']}")
            return "county" if fields["LSAD"] == "06" else "county_equivalent"
        return {"C7": "independent_city", "H1": "county", "H6": "county_equivalent"}[fields["CLASSFP"]]
    if layer == "place":
        return {"G4110": "incorporated_place", "G4210": "census_designated_place"}[fields["MTFCC"]]
    raise ValueError(f"Unexpected TIGER layer or feature class: {layer}")


def read_areas(inputs, lock, *, national=False):
    areas = {}
    counts = defaultdict(Counter)
    states = sorted(lock["expected_counts"])
    if not states or any(not re.fullmatch(r"[0-9]{2}", s) for s in states):
        raise ValueError("Invalid jurisdiction scope")
    state_filter = "STATEFP IN (" + ",".join(f"'{s}'" for s in states) + ")"
    for source in lock["files"]:
        path = inputs / source["filename"]
        if path.stat().st_size != source["bytes"] or sha256(path) != source["sha256"]:
            raise ValueError(f"Source checksum or size differs: {path.name}")
        layer, scope = source["layer"], source["scope"]
        predicate = state_filter if scope == "us" else None
        metadata, _, shapes, columns = read(f"/vsizip/{path.resolve()}/{path.stem}.shp", where=predicate)
        if metadata["crs"] != lock["source_crs"]:
            raise ValueError(f"Unexpected source CRS in {path.name}")
        for wkb, values in zip(shapes, zip(*columns, strict=True), strict=True):
            fields = dict(zip(metadata["fields"], values, strict=True))
            state, geoid = fields["STATEFP"], fields["GEOID"]
            if (state not in lock["expected_counts"] or scope not in ("us", state)
                    or not re.fullmatch(rf"[0-9]{{{LAYERS[layer]}}}", geoid) or not geoid.startswith(state)):
                raise ValueError(f"Unexpected {layer} identity {geoid} in {path.name}")
            area_id = f"us-{layer}-{geoid}"
            if area_id in areas:
                raise ValueError(f"Duplicate {area_id}")
            geom = shapely.from_wkb(wkb)
            problem = geometry_issue(geom)
            issue = lock["reviewed_geometry_issues"].get(area_id)
            if problem and issue != problem:
                raise ValueError(f"Unreviewed geometry issue for {area_id}: {problem}")
            if issue and issue != (problem or "boundary_disagreement"):
                raise ValueError(f"Stale review for {area_id}")
            areas[area_id] = Area(area_id, layer, kind_for(layer, fields, national=national), fields, geom, issue)
            counts[state][layer] += 1
    if counts != lock["expected_counts"] or lock["reviewed_geometry_issues"].keys() - areas.keys():
        raise ValueError("Source inventory differs from the reviewed release scope")
    return areas


def county_links(areas, *, national=False):
    """Require positive area; touching a county border alone confers no membership."""
    counties = [area for area in areas.values() if area.layer == "county"]
    if any(a.issue for a in areas.values() if a.layer in ("state", "county")):
        raise ValueError("Pilot requires reviewed complete state and county footprints")
    for state in (a for a in areas.values() if a.layer == "state"):
        parts = [c.geometry for c in counties if c.fields["STATEFP"] == state.fields["STATEFP"]]
        if not shapely.coverage_is_valid(parts) or not state.geometry.equals(shapely.coverage_union_all(parts)):
            raise ValueError(f"Counties do not partition {state.id}")
    tree = shapely.STRtree([c.geometry for c in counties])
    shapely.prepare([c.geometry for c in counties])
    links = []
    for place in areas.values():
        if place.layer != "place" or place.issue:
            continue
        matches = []
        for index in tree.query(place.geometry):
            county = counties[index]
            if county.fields["STATEFP"] != place.fields["STATEFP"]:
                continue
            if county.geometry.covers(place.geometry) or county.geometry.relate_pattern(place.geometry, "2********"):
                matches.append(county)
        if len(matches) == 1:
            footprint = matches[0].geometry
        else:
            footprint = shapely.union_all([c.geometry for c in matches])
        if not footprint.covers(place.geometry):
            raise ValueError(f"Incomplete county coverage for {place.id}")
        equivalent = place.fields["CLASSFP"] in ("C5", "C7")
        if national and place.fields["CLASSFP"] != "C7":
            # C5 describes county-subdivision independence. A county role
            # additionally needs coincident territory and a consolidated government.
            equivalent = (place.fields["MTFCC"] == "G4110" and len(matches) == 1
                          and matches[0].fields["CLASSFP"] == "H6"
                          and matches[0].geometry.equals(place.geometry))
        if equivalent and (len(matches) != 1 or not matches[0].geometry.equals(place.geometry)
                           or (national and place.fields["CLASSFP"] == "C7" and matches[0].fields["CLASSFP"] != "C7")):
            raise ValueError(f"Unverified equivalent roles for {place.id}")
        links.extend((place.id, c.id, int(equivalent)) for c in matches)
    return sorted(links)


AREA_SCHEMA = """
CREATE TABLE areas (
    id TEXT PRIMARY KEY, layer TEXT NOT NULL, kind TEXT NOT NULL,
    geoid TEXT NOT NULL, geoidfq TEXT NOT NULL, statefp TEXT NOT NULL,
    name TEXT NOT NULL, name_with_type TEXT NOT NULL, lsad TEXT NOT NULL,
    classfp TEXT, mtfcc TEXT NOT NULL, funcstat TEXT NOT NULL, cbsafp TEXT,
    browse_parent_id TEXT REFERENCES areas(id),
    assignment_wkb BLOB, unavailable_reason TEXT,
    CHECK ((assignment_wkb IS NULL) = (unavailable_reason IS NOT NULL))
)"""
LINK_SCHEMA = """
CREATE TABLE place_counties (
    place_id TEXT REFERENCES areas(id) NOT NULL, county_id TEXT REFERENCES areas(id) NOT NULL,
    equivalent_roles INTEGER NOT NULL CHECK(equivalent_roles IN (0,1)),
    PRIMARY KEY(place_id, county_id)
) WITHOUT ROWID;
CREATE INDEX county_places ON place_counties(county_id, place_id);
"""


def write_catalogue(path, areas, links):
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("PRAGMA foreign_keys=ON")
        db.executescript(AREA_SCHEMA + " WITHOUT ROWID;" + LINK_SCHEMA)
        insert_areas(db, areas, links)


def insert_areas(db, areas, links):
    for area in sorted(areas.values(), key=lambda a: (a.layer != "state", a.id)):
        f = area.fields
        parent = None if area.layer == "state" else "us-state-" + f["STATEFP"]
        wkb = None if area.issue else shapely.to_wkb(area.geometry, byte_order=1)
        db.execute("INSERT INTO areas VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (
            area.id, area.layer, area.kind, f["GEOID"], f["GEOIDFQ"], f["STATEFP"],
            f["NAME"], f.get("NAMELSAD", f["NAME"]), f["LSAD"], f.get("CLASSFP"),
            f["MTFCC"], f["FUNCSTAT"], f.get("CBSAFP"), parent, wkb, area.issue))
    db.executemany("INSERT INTO place_counties VALUES (?,?,?)", links)


def inventory(db, lock):
    counts = defaultdict(Counter)
    kinds = defaultdict(dict)
    for state, layer, kind, number in db.execute(
            "SELECT statefp, layer, kind, count(*) FROM areas GROUP BY statefp, layer, kind"):
        counts[state][layer] += number
        kinds[state][kind] = number
    if counts != lock["expected_counts"]:
        raise ValueError("Catalogue differs from reviewed jurisdiction counts")
    gaps = dict(db.execute("SELECT id, unavailable_reason FROM areas WHERE unavailable_reason IS NOT NULL ORDER BY id"))
    if gaps != lock["reviewed_geometry_issues"]:
        raise ValueError("Catalogue differs from reviewed geometry qualifications")
    if db.execute("""
        SELECT id FROM areas AS a WHERE layer='place' AND assignment_wkb IS NOT NULL AND
        NOT EXISTS (SELECT 1 FROM place_counties WHERE place_id=a.id) LIMIT 1
    """).fetchone():
        raise ValueError("Missing county membership for an available place")
    if db.execute("""
        SELECT 1 FROM place_counties r JOIN areas p ON p.id=r.place_id JOIN areas c ON c.id=r.county_id
        WHERE p.layer!='place' OR c.layer!='county' OR p.statefp!=c.statefp OR p.assignment_wkb IS NULL LIMIT 1
    """).fetchone():
        raise ValueError("Invalid place/county membership")
    link_count, equivalents = db.execute("SELECT count(*), total(equivalent_roles) FROM place_counties").fetchone()
    multi = db.execute("SELECT count(*) FROM (SELECT place_id FROM place_counties GROUP BY place_id HAVING count(*)>1)").fetchone()[0]
    return {
        "format": "us-pilot-inventory.v1", "assignment_crs": lock["source_crs"],
        "by_statefp": {s: dict(sorted(c.items())) for s, c in sorted(kinds.items())},
        "area_count": sum(n.total() for n in counts.values()), "place_county_links": link_count,
        "multi_county_places": multi, "equivalent_place_county_pairs": int(equivalents),
        "unavailable_assignment": gaps,
    }


@contextmanager
def open_readonly(path):
    uri = path.resolve().as_uri() + "?immutable=1&mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA query_only=ON")
        yield db


def release_files(release_format):
    if release_format == RELEASE_FORMAT:
        return FILES
    if release_format in (DISPLAY_FORMAT, NATIONAL_FORMAT):
        return (*FILES, *display.LIMITS)
    raise ValueError("Unknown release format or file inventory")


def load_release(directory, expected_version=None, *, root_path=""):
    directory = Path(directory)
    if any(p.is_symlink() or not p.is_file() for p in directory.iterdir()):
        raise ValueError("Invalid release file")
    manifest = directory / "manifest.json"
    version = sha256(manifest)
    if expected_version is not None and version != expected_version:
        raise ValueError("Dataset version differs from pin")
    contents = read_json(manifest)
    names = release_files(contents["format"])
    if set(contents["files"]) != set(names):
        raise ValueError("Unknown release format or file inventory")
    if {p.name for p in directory.iterdir()} != {*names, "manifest.json"}:
        raise ValueError("Unexpected release file inventory")
    if contents["format"] == NATIONAL_FORMAT:
        from totally_normal_maps.releases import MAX_FILE_BYTES, MAX_RELEASE_BYTES
        sizes = [(directory / name).stat().st_size for name in names]
        if max(sizes) > MAX_FILE_BYTES or sum(sizes) + manifest.stat().st_size > MAX_RELEASE_BYTES:
            raise ValueError("National release exceeds the release budget")
    for name in names:
        if name in display.LIMITS and (directory / name).stat().st_size > display.LIMITS[name]:
            raise ValueError(f"Oversized display file: {name}")
        path = directory / name
        if contents["files"][name] != {"bytes": path.stat().st_size, "sha256": sha256(path)}:
            raise ValueError(f"Release integrity check failed: {name}")
    national = contents["format"] == NATIONAL_FORMAT
    lock = read_json(NATIONAL_LOCK if national else SOURCE_LOCK)
    if read_json(directory / "sources.json") != lock:
        raise ValueError("Release source inventory differs from reviewed inputs")
    with open_readonly(directory / "catalogue.sqlite3") as db:
        if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)] or db.execute("PRAGMA foreign_key_check").fetchone():
            raise ValueError("Catalogue failed integrity checks")
        expected_inventory = inventory(db, lock)
        if national:
            from .national import check_index
            check_index(db)
            expected_inventory["format"] = "us-national-inventory.v1"
            expected_inventory["assignment_crs"] = "EPSG:4326"
        if read_json(directory / "inventory.json") != expected_inventory:
            raise ValueError("Inventory differs from catalogue")
        packages = (display.DisplayIndex(directory, db, lock, contents["files"], version, root_path=root_path)
                    if contents["format"] != RELEASE_FORMAT else None)
    return version, packages


def verify(directory, expected_version=None):
    version, packages = load_release(directory, expected_version)
    if packages:
        directory = Path(directory)
        with open_readonly(directory / "catalogue.sqlite3") as db:
            if read_json(directory / "manifest.json")["format"] == NATIONAL_FORMAT:
                from .national import verify_preparation
                verify_preparation(db)
            for name, expected in display.prepared_files(db, read_json(directory / "sources.json")).items():
                if (directory / name).read_bytes() != expected:
                    raise ValueError(f"Display file differs from source preparation: {name}")
    return version


def seal(staging, release_format, names):
    write_json(staging / "manifest.json", {
        "format": release_format,
        "files": {name: {"bytes": (staging / name).stat().st_size, "sha256": sha256(staging / name)}
                  for name in names}})
    return verify(staging)


def prepare_display(source, destination, expected_version):
    source = Path(source)
    verify(source, expected_version)
    manifest = read_json(source / "manifest.json")
    if manifest["format"] != RELEASE_FORMAT:
        raise ValueError("Display preparation requires a lookup-only base release")
    with new_directory(destination) as staging:
        for name in (*FILES, "manifest.json"):
            shutil.copyfile(source / name, staging / name)
        verify(staging, expected_version)
        with open_readonly(staging / "catalogue.sqlite3") as db:
            for name, content in display.prepared_files(db, read_json(staging / "sources.json")).items():
                (staging / name).write_bytes(content)
        version = seal(staging, DISPLAY_FORMAT, (*FILES, *display.LIMITS))
    return version


def build(inputs, destination):
    lock = read_json(SOURCE_LOCK)
    with new_directory(destination) as staging:
        areas = read_areas(Path(inputs), lock)
        links = county_links(areas)
        write_catalogue(staging / FILES[0], areas, links)
        write_json(staging / "sources.json", lock)
        with open_readonly(staging / "catalogue.sqlite3") as db:
            write_json(staging / "inventory.json", inventory(db, lock))
        version = seal(staging, RELEASE_FORMAT, FILES)
    return version


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    build_cmd = commands.add_parser("build")
    build_cmd.add_argument("sources", type=Path)
    build_cmd.add_argument("destination", type=Path)
    prepare = commands.add_parser("prepare-display")
    prepare.add_argument("source", type=Path)
    prepare.add_argument("destination", type=Path)
    prepare.add_argument("--version", required=True)
    verify_cmd = commands.add_parser("verify")
    verify_cmd.add_argument("directory", type=Path)
    verify_cmd.add_argument("--version")
    args = parser.parse_args()
    if args.command == "build":
        print(build(args.sources, args.destination))
    elif args.command == "prepare-display":
        print(prepare_display(args.source, args.destination, args.version))
    else:
        print(verify(args.directory, args.version))


if __name__ == "__main__":
    main()
