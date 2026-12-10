"""Stream opaque caller pins through a pinned US assignment release, entirely offline."""
import argparse
from contextlib import closing, contextmanager
import gzip
import json
from pathlib import Path
import sqlite3

from totally_normal_maps.api import PointInput
from totally_normal_maps.catalogue import new_directory, write_json
from .assignment_changes import RULE_REVISION
from .lookup import USLookup


class Pin(PointInput):
    id: str


@contextmanager
def input_lines(path):
    with path.open("rb") as stream:
        if stream.peek(2)[:2] == b"\x1f\x8b":
            with gzip.GzipFile(fileobj=stream) as decoded:
                yield decoded
        else:
            yield stream


def write_answers(lookup, paths, output):
    count = 0
    with new_directory(output) as staging:
        index = staging / "seen.sqlite3"
        with (closing(sqlite3.connect(index)) as db, lookup.assignment_reader() as assign,
              (staging / "answers.jsonl.gz").open("wb") as raw,
              gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0) as answers):
            db.execute("CREATE TABLE seen (id TEXT PRIMARY KEY, answer TEXT NOT NULL) WITHOUT ROWID")
            for part, path in enumerate(paths, 1):
                with input_lines(path) as lines:
                    for line, data in enumerate(lines, 1):
                        try:
                            pin = Pin.model_validate(json.loads(data.decode("utf-8")))
                            pin.id.encode("utf-8", errors="strict")
                        except (ValueError, RecursionError):
                            raise ValueError(f"Invalid pin in input {part}, line {line}") from None
                        answer = assign(pin.longitude, pin.latitude)
                        value = json.dumps(answer, separators=(",", ":"))
                        inserted = db.execute("INSERT OR IGNORE INTO seen VALUES (?,?)", (pin.id, value))
                        if not inserted.rowcount:
                            existing, = db.execute("SELECT answer FROM seen WHERE id=?", (pin.id,)).fetchone()
                            if existing != value:
                                raise ValueError(f"Conflicting answers for repeated ID in input {part}, line {line}")
                            continue
                        answers.write((json.dumps({"id": pin.id, **answer}, ensure_ascii=False,
                                                 separators=(",", ":")) + "\n").encode())
                        count += 1
            db.commit()
        index.unlink()
        manifest = {"dataset_version": lookup.version, "assignment_rule_revision": RULE_REVISION, "rows": count}
        write_json(staging / "manifest.json", manifest)
    return manifest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", required=True, type=Path)
    parser.add_argument("--version", required=True, help="Expected active US manifest SHA-256")
    parser.add_argument("--output", required=True, type=Path, help="New private directory for answers and manifest")
    parser.add_argument("pins", nargs="+", type=Path)
    args = parser.parse_args()
    result = write_answers(USLookup(args.dataset, args.version), args.pins, args.output)
    print(json.dumps(result))


if __name__ == "__main__":
    main()
