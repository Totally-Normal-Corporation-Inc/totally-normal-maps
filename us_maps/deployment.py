"""Assemble and serve a US image with its independently reviewed dataset lock."""
import argparse
import json
import os
from pathlib import Path
import re
import shutil

from totally_normal_maps.api import Settings, cover_settings
from totally_normal_maps.catalogue import new_directory, read_json, write_json
from . import pilot
from .api import create_app


LOCK = Path(__file__).with_name("dataset.lock.json")
SELECTIONS = ("current", "previous")


def read_pin(selection):
    lock = read_json(LOCK, max_bytes=4096)
    if (selection not in SELECTIONS or set(lock) != {"country", "schema_version", *SELECTIONS}
            or type(lock["schema_version"]) is not int or lock["schema_version"] != 1 or lock["country"] != "US"):
        raise ValueError("Invalid US dataset lock or selection")
    record = lock[selection]
    if (not isinstance(record, dict) or set(record) != {"format", "manifest_sha256"}
            or record["format"] not in {pilot.RELEASE_FORMAT, pilot.DISPLAY_FORMAT, pilot.NATIONAL_FORMAT}
            or not isinstance(record["manifest_sha256"], str)
            or not re.fullmatch("[0-9a-f]{64}", record["manifest_sha256"])):
        raise ValueError("Invalid US release pin")
    return record


def assemble(source, output, selection):
    pin = read_pin(selection)
    pilot.verify(source, pin["manifest_sha256"])
    manifest = read_json(source / "manifest.json")
    if manifest["format"] != pin["format"]:
        raise ValueError("US release format differs from lock")
    with new_directory(output) as staging:
        data = staging / "dataset"
        data.mkdir()
        for name in (*pilot.release_files(pin["format"]), "manifest.json"):
            shutil.copyfile(source / name, data / name)
        pilot.verify(data, pin["manifest_sha256"])
        write_json(staging / "active.json", {"selection": selection, **pin})
    return pin["manifest_sha256"]


def settings_for_bundle(directory):
    record = read_json(directory / "active.json", max_bytes=1024)
    selection = record.get("selection")
    pin = read_pin(selection)
    if record != {"selection": selection, **pin}:
        raise ValueError("US deployment record differs from dataset lock")
    try:
        tokens = json.loads(os.environ.get("US_MAPS_API_TOKENS", "{}"))
        rate = int(os.environ.get("US_MAPS_REQUESTS_PER_MINUTE", "120"))
    except (ValueError, TypeError):
        raise ValueError("Invalid US token or quota configuration") from None
    hosts = tuple(h.strip() for h in os.environ.get("US_MAPS_ALLOWED_HOSTS", "127.0.0.1,localhost,::1").split(",") if h.strip())
    return Settings(dataset=directory / "dataset", manifest_sha256=pin["manifest_sha256"], tokens=tokens,
                    requests_per_minute=rate, allowed_hosts=hosts, mode="production",
                    **cover_settings("US_MAPS"))


def main():
    import uvicorn
    p = argparse.ArgumentParser(description=__doc__)
    commands = p.add_subparsers(dest="command", required=True)
    build = commands.add_parser("assemble")
    build.add_argument("source", type=Path)
    build.add_argument("output", type=Path)
    build.add_argument("--selection", choices=SELECTIONS, default="current")
    serve = commands.add_parser("serve")
    serve.add_argument("directory", type=Path)
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8000)
    args = p.parse_args()
    if args.command == "assemble":
        print(assemble(args.source, args.output, args.selection))
        return
    app = create_app(settings_for_bundle(args.directory), root_path=os.environ.get("US_MAPS_ROOT_PATH", ""))
    uvicorn.run(app, host=args.host, port=args.port, access_log=False, proxy_headers=False)


if __name__ == "__main__":
    main()
