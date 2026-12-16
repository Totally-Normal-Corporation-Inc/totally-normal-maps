"""Compare full state/place assignment inputs using a verified predecessor baseline."""
import argparse
from collections import defaultdict
import hashlib
import logging
from pathlib import Path

import shapely

from totally_normal_maps.catalogue import CatalogueError, read_json, write_json
from totally_normal_maps.display_packages import file_signature
from totally_normal_maps.population import digest, encoded
from .pilot import open_readonly, verify

RULE_REVISION = "us-state-place.v1"
BASELINES = Path(__file__).with_name("assignment-baselines.json")
LOCK = Path(__file__).with_name("dataset.lock.json")


def state_inventory(db):
    """Omit names, county relationships and display geometry from the assignment identity."""
    states = {}
    places = defaultdict(hashlib.sha256)
    for uid, statefp, layer, blob, reason in db.execute("""
        SELECT id, statefp, layer, assignment_wkb, unavailable_reason
        FROM areas WHERE layer IN ('state','place') ORDER BY id
    """):
        state = "us-state-" + statefp
        shape_hash = hashlib.sha256(blob).hexdigest() if blob is not None else None
        if layer == "state":
            if uid != state or blob is None or reason is not None:
                raise ValueError("Incomplete state assignment evidence")
            states[state] = {"shape_sha256": shape_hash, "bounds": list(shapely.from_wkb(blob).bounds)}
        else:
            places[state].update(encoded([uid, reason, shape_hash]) + b"\n")
    if places.keys() - states.keys():
        raise ValueError("Place has no containing state record")
    for state, record in states.items():
        record["inventory_sha256"] = places[state].hexdigest()
    return states


def baseline(directory, version):
    path = directory / "catalogue.sqlite3"
    before = file_signature(path)
    verify(directory, version)
    with open_readonly(path) as db:
        states = state_inventory(db)
    if file_signature(path) != before:
        raise ValueError("US catalogue changed during baseline generation")
    evidence = {"sha256": version, "rule_revision": RULE_REVISION, "states": states}
    return {**evidence, "inventory_sha256": digest(evidence)}


def intersects(a, b):
    return a[0] <= b[2] and b[0] <= a[2] and a[1] <= b[3] and b[1] <= a[3]


def changed_states(old, new):
    changed = set()
    moved_bounds = []
    for state in old.keys() | new.keys():
        before, after = old.get(state), new.get(state)
        if before == after:
            continue
        changed.add(state)
        if not before or not after or before["shape_sha256"] != after["shape_sha256"]:
            moved_bounds.extend(r["bounds"] for r in (before, after) if r)
    # An unchanged state's venues can gain or lose a second state at a shifted border.
    for states in (old, new):
        for state, record in states.items():
            if any(intersects(record["bounds"], box) for box in moved_bounds):
                changed.add(state)
    return sorted(changed)


def comparison(db, version):
    lock = read_json(LOCK)
    if lock["current"]["manifest_sha256"] != version:
        return None, None
    previous = lock["previous"]["manifest_sha256"]
    try:
        records = read_json(BASELINES, max_bytes=131072)
        for record in records:
            if record["sha256"] != previous or record["rule_revision"] != RULE_REVISION:
                continue
            checksum = record.pop("inventory_sha256")
            if checksum != digest(record):
                raise ValueError("US assignment baseline integrity mismatch")
            return previous, changed_states(record["states"], state_inventory(db))
    except (OSError, ValueError, TypeError, KeyError, CatalogueError):
        logging.getLogger(__name__).warning("US predecessor assignment comparison unavailable for %s", version)
    return previous, None


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--release", nargs=2, action="append", required=True, metavar=("DIRECTORY", "PIN"))
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    records = [baseline(Path(directory), pin) for directory, pin in args.release]
    write_json(args.output, records)
