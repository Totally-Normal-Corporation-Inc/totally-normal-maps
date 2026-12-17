"""Discover Canadian municipal Wikidata identities and collect Commons metadata."""
import argparse
from collections import Counter, defaultdict
from functools import partial
import hashlib
import json
from pathlib import Path
import re
import sys

from .area_links import export_links
from .cover_batch import Snapshot, request_json
from .cover_candidates import atomic_write, export, validate_identities
from .cover_catalogue import ITEM_PATTERN, load_catalogue

QUERY = """SELECT ?item ?code ?end ?dissolved ?photo ?banner ?site ?category ?relation WHERE {
  ?item p:P3012 ?statement .
  ?statement ps:P3012 ?code ; wikibase:rank ?rank .
  FILTER(?rank != wikibase:DeprecatedRank && REGEX(STR(?code), "^[0-9]{7}$"))
  OPTIONAL { ?statement pq:P582 ?end }
  OPTIONAL { ?item wdt:P576 ?dissolved }
  OPTIONAL { ?item wdt:P18 ?photo }
  OPTIONAL { ?item wdt:P948 ?banner }
  OPTIONAL {
    ?item p:P856 ?ws .
    ?ws a wikibase:BestRank ; ps:P856 ?site .
    FILTER NOT EXISTS { ?ws pq:P582 ?siteEnd }
  }
  OPTIONAL {
    ?item p:P373 ?cs .
    ?cs a wikibase:BestRank ; ps:P373 ?category .
    FILTER NOT EXISTS { ?cs pq:P582 ?categoryEnd }
  }
  OPTIONAL {
    ?item p:P402 ?rs .
    ?rs a wikibase:BestRank ; ps:P402 ?relation .
    FILTER NOT EXISTS { ?rs pq:P582 ?relationEnd }
  }
}"""


def save(path, obj):
    atomic_write(path, (json.dumps(obj, indent=2, ensure_ascii=False) + "\n").encode())


def current_areas(dataset):
    for area in dataset.areas.values():
        if area["level"] != "municipality" or area.get("lifecycle_status") == "superseded":
            continue
        metadata = dataset.populations.get(area["id"], {}).get("metadata", {})
        yield dict(id=area["id"], name=area["name"], province=area["province_id"][3:].upper(),
                   kind=area["source_type"], population=(metadata.get("population") or {}).get("count"))


def renumberings(path, areas):
    """Only direct Statistics Canada code changes, never annexations or mergers."""
    from .catalogue import sha256
    from .population import interim_rows
    plan = json.loads(Path(__file__).with_name("population-2021.json").read_bytes())
    source = plan["sources"]["interim2024"]
    if sha256(path) != source["sha256"]:
        raise ValueError("Expected the pinned 2024 interim table")
    current = {a["id"].removeprefix("ca-csd-"): a for a in areas}
    return direct_changes(current, interim_rows(path, source["encoding"])), source["download_url"]


def direct_changes(current, rows):
    changes = {}
    for row in rows:
        new, old = row["Gaining CSDuid"], row["Losing CSDuid"]
        if row["Gaining CSD Change Code"] != "7" or new not in current:
            continue
        if (row["Gaining CSD Change Code Description"] != "SGC code change"
                or current[new]["name"] != row["Gaining CSDname"] or current[new]["kind"] != row["Gaining CSDtype"]
                or old in current or new in changes or old in changes.values()):
            raise ValueError(f"Unverified code change for {new}")
        changes[new] = old
    return changes


def inventory(areas, result, changes, evidence):
    active = defaultdict(set)
    historical = defaultdict(set)
    media = defaultdict(set)
    assigned = defaultdict(set)
    for row in result["results"]["bindings"]:
        code = row["code"]["value"]
        item = row["item"]["value"].removeprefix("http://www.wikidata.org/entity/")
        if not re.fullmatch(r"[0-9]{7}", code) or not re.fullmatch(ITEM_PATTERN, item):
            raise ValueError("Invalid Wikidata code or item")
        if "end" in row or "dissolved" in row:
            historical[code].add(item)
            continue
        active[code].add(item)
        for key in ("photo", "banner"):
            if key in row:
                media[item].add(key)
    if not active:
        raise ValueError("Empty Wikidata inventory")
    matches = {}
    for area in areas:
        code = area["id"].removeprefix("ca-csd-")
        lookup = code if active[code] else changes.get(code, code)
        matches[code] = lookup
        for item in active[lookup]:
            assigned[item].add(code)
    for area in sorted(areas, key=lambda a: a["id"]):
        uid = area["id"]
        code = uid.removeprefix("ca-csd-")
        lookup = matches[code]
        items = sorted(active[lookup])
        record = dict(area, items=items, media=[])
        if not re.fullmatch(r"ca-csd-[0-9]{7}", uid):
            record["status"] = "special_id"
        elif not items:
            record["items"] = sorted(historical[code] | historical[lookup])
            record["status"] = "historical" if record["items"] else "unmatched"
        elif len(items) > 1 or len(assigned[items[0]]) > 1:
            record["status"] = "ambiguous"
        else:
            identity = dict(area_id=uid, code=code, item=items[0], property="P3012")
            if lookup != code:
                identity.update(former_code=lookup, evidence=evidence)
            record.update(identity=identity, status="exact" if lookup == code else "renumbered",
                          media=sorted(media[items[0]]))
        yield record


def prepare_inventory(root, areas, version, result, interim=None):
    changes, evidence = renumberings(interim, areas) if interim else ({}, None)
    records = list(inventory(areas, result, changes, evidence))
    identities = [r["identity"] for r in records if "identity" in r]
    selected = [r["identity"] for r in records if r["media"]]
    validate_identities(identities)
    if selected:
        validate_identities(selected)
    save(root / "inventory.json", dict(dataset_version=version, areas=records))
    save(root / "identities.json", identities)
    save(root / "unresolved-identities.json", [r for r in records if "identity" not in r])
    save(root / "national.json", selected)
    print(f"{len(selected)} areas with media among {len(identities)} matches for {len(records)} areas",
          file=sys.stderr)
    return records


def summarize(root, records, version):
    report = json.loads((root / "review.json").read_bytes())
    digest = report["catalogue_sha256"]
    load_catalogue(root / "candidates.json", digest, {r["id"] for r in records})
    results = {r["area_id"]: r for r in report["areas"]}
    counts = defaultdict(Counter)
    for row in records:
        result = results.get(row["id"], {})
        candidates = result.get("candidates", [])
        for scope in ("CA", row["province"]):
            counts[scope].update(areas=1, matched=int("identity" in row), queried=int(bool(result)),
                                 covered=int(bool(candidates)), candidates=len(candidates),
                                 skipped_files=len(result.get("skipped", [])))
    summary = dict(dataset_version=version, catalogue_sha256=digest,
                   identities=Counter(r["status"] for r in records), coverage=dict(sorted(counts.items())))
    save(root / "coverage.json", summary)
    return summary


def run(root, version, areas, fetch, *, interim=None, resume=False, discover_only=False):
    # A cache is a point-in-time snapshot. Never silently mix it with a new discovery.
    discovery = root / "discovery.json"
    binding = root / "snapshot.json"
    if resume:
        snapshot = json.loads(binding.read_bytes())
        body = discovery.read_bytes()
        if (snapshot["dataset_version"] != version or snapshot["query"] != QUERY
                or snapshot["discovery_sha256"] != hashlib.sha256(body).hexdigest()
                or snapshot["use_interim"] != bool(interim)):
            raise ValueError("Discovery changed or belongs to another run. Start in a fresh directory.")
        result = json.loads(body)
    else:
        if root.exists() and any(root.iterdir()):
            raise ValueError("Use an empty output directory, or --resume for the same run")
        result = fetch("query.wikidata.org", query=QUERY)
        root.mkdir(parents=True, exist_ok=True)
        save(discovery, result)
        save(binding, dict(dataset_version=version, query=QUERY, use_interim=bool(interim),
                           discovery_sha256=hashlib.sha256(discovery.read_bytes()).hexdigest()))
    records = prepare_inventory(root, areas, version, result, interim)
    links = export_links(root / "area-links.json", records, result, version)
    save(root / "links-report.json", links)
    print(f"Municipal references: {links}", file=sys.stderr)
    if discover_only:
        return
    rows = [r["identity"] for r in records if r["media"]]
    cache = Snapshot(root / "cache", fetch)
    cache.prepare(rows)
    export(rows, cache, root / "candidates.json", report=root / "review.json")
    summarize(root, records, version)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=Path("dataset.source.json"))
    parser.add_argument("--contact", required=True, help="Public maintainer URL or email")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--from-lock", type=Path, metavar="DIR",
                        help="Fetch or reuse the pinned public dataset in DIR instead of a local build")
    parser.add_argument("--interim", type=Path, help="Pinned Statistics Canada 2024 interim CSV")
    parser.add_argument("--discover-only", action="store_true")
    parser.add_argument("--resume", action="store_true")
    args = parser.parse_args()
    from .dataset import Dataset
    try:
        source = json.loads(args.source.read_bytes())
        if not source.get("manifest_sha256"):
            raise ValueError("A pinned Canadian release is required")
        directory = args.source.parent / source["directory"]
        if args.from_lock:
            from .distribution import read_lock, unpack_dataset
            lock = read_lock(args.source.parent / "dataset.lock.json")
            if lock["manifest_sha256"] != source["manifest_sha256"]:
                raise ValueError("The source and public release differ. Select the correct release.")
            if not args.from_lock.exists():
                unpack_dataset(lock, args.from_lock)
            directory = args.from_lock / "dataset"
        dataset = Dataset(directory, source["manifest_sha256"])
        areas, version = list(current_areas(dataset)), dataset.version
        del dataset
        run(args.output, version, areas, partial(request_json, contact=args.contact),
            interim=args.interim, resume=args.resume, discover_only=args.discover_only)
    except (OSError, KeyError, ValueError, TypeError) as exc:
        parser.exit(1, f"Cover sweep failed: {exc}\n")


if __name__ == "__main__":
    main()
