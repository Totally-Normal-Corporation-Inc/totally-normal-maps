"""Reproduce the reviewed CBSA name table from a local Census Gazetteer ZIP."""
import argparse
import csv
import hashlib
import io
import json
from pathlib import Path
from zipfile import ZipFile


REFERENCE = Path(__file__).resolve().parents[1] / "us_maps" / "cbsa-2026.json"


def prepare(archive, reference):
    data = archive.read_bytes()
    if len(data) != reference["bytes"] or hashlib.sha256(data).hexdigest() != reference["sha256"]:
        raise ValueError("Gazetteer differs from reviewed source")
    names = {}
    with ZipFile(io.BytesIO(data)) as z, z.open(reference["member"]) as f:
        for row in csv.DictReader(io.TextIOWrapper(f, encoding="utf-8"), delimiter="|"):
            code, name = row["GEOID"], row["NAME"]
            kind = {"1": "metropolitan", "2": "micropolitan"}[row["CBSA_TYPE"]]
            if (len(code) != 5 or not code.isascii() or not code.isdigit() or code in names
                    or not name or any(c in name for c in "\n\t\r")):
                raise ValueError("Invalid Census CBSA row")
            names[code] = f"{code}\t{kind}\t{name}\n"
    return "".join(names[k] for k in sorted(names)).encode()


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("archive", type=Path)
    p.add_argument("output", type=Path)
    args = p.parse_args()
    reference = json.loads(REFERENCE.read_bytes())
    content = prepare(args.archive, reference)
    if hashlib.sha256(content).hexdigest() != reference["inventory_sha256"]:
        p.error("Derived names differ from the reviewed inventory")
    args.output.write_bytes(content)
