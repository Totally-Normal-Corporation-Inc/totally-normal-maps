"""Explicit offline build. Public geography only. No cloud or promotion privileges."""
import argparse
from datetime import datetime
import gzip
import importlib.metadata
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
from tempfile import TemporaryDirectory

from . import routing


def graph(source, work, timezone, jobs):
    import valhalla

    if not 1 <= jobs <= 16 or importlib.metadata.version("pyvalhalla") != routing.ENGINE:
        raise ValueError("Unsupported builder or concurrency")
    work.mkdir(exist_ok=False)
    tiles = work / "tiles"
    tiles.mkdir()
    archive = work / "graph.tar"
    config = valhalla.get_config(tile_dir=tiles, tile_extract="", verbose=True)
    config["mjolnir"].update(tile_extract=str(archive), concurrency=jobs,
                             admin=str(work / "admin.sqlite"), timezone=str(timezone))
    config["additional_data"]["elevation"] = str(work / "no-elevation")
    conf = work / "build.json"
    conf.write_bytes(routing.encode(config))
    env = dict(os.environ, PATH=str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"])
    for tool, args in (("valhalla_build_admins", [source]), ("valhalla_build_tiles", [source]),
                       ("valhalla_build_extract", [])):
        print(tool, flush=True)
        subprocess.run([str(Path(sys.executable).with_name(tool)), "-c", conf, *args],
                       check=True, cwd=work, env=env)
    return archive


def pack_display(source, digest, work, target):
    from . import outdoor_osm, outdoors
    from .outdoor_display import OutdoorRelease

    database = work / "outdoors.sqlite"
    outdoor_osm.prepare(source, digest, database)
    output = work / "outdoors"
    version = outdoors.build(database, output)
    root = output / version
    release = OutdoorRelease(root, version)
    with tarfile.open(target, "w:gz", compresslevel=3) as archive:
        for path in sorted(root.rglob("*")):
            if path.is_file():
                archive.add(path, arcname=path.relative_to(root), recursive=False)
    return version, json.loads(release.manifest)["counts"]


def build(source, digest, timezone, timezone_sha, output, jobs=4):
    import osmium

    source, timezone, output = (Path(p).resolve() for p in (source, timezone, output))
    routing.check_file(source, digest, 16 << 30)
    routing.check_file(timezone, timezone_sha, 512 << 20)
    stamp = osmium.FileProcessor(source).header.get("osmosis_replication_timestamp")
    if not stamp or datetime.fromisoformat(stamp).tzinfo is None:
        raise ValueError("Missing OSM timestamp")
    output.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=output) as directory:
        root = Path(directory)
        archive = graph(source, root / "build", timezone, jobs)
        print("Preparing outdoor layers", flush=True)
        packed = root / "outdoors.tar.gz"
        display, counts = pack_display(source, digest, root, packed)
        routing.check_file(timezone, timezone_sha, 512 << 20)
        return package(digest, stamp, timezone_sha, archive, packed, display, counts, root, output)


def package(digest, stamp, timezone_sha, archive, packed, display, counts, root, output):
    candidate = root / "candidate"
    candidate.mkdir()
    samples = routing.probe(routing.actor(archive))
    with archive.open("rb") as src, gzip.GzipFile(
            filename=str(candidate / "graph.tar.gz"), mode="xb", compresslevel=3, mtime=0) as dst:
        shutil.copyfileobj(src, dst, 1024 * 1024)
    (candidate / "outdoors.tar.gz").hardlink_to(packed)
    manifest = {
        "schema": routing.SCHEMA, "engine": routing.ENGINE, "source_sha256": digest,
        "source_timestamp": stamp, "timezone_sha256": timezone_sha,
        "attribution": routing.CREDIT, "probes_km": samples,
        "display": display, "counts": counts, "graph": routing.metadata(archive),
        "files": {name: routing.metadata(candidate / name) for name in routing.ARCHIVES},
    }
    body = routing.encode(manifest)
    pin = routing.sha(body)
    routing.read_manifest(body, pin)
    (candidate / "manifest.json").write_bytes(body)
    candidate.rename(output / pin)
    return pin


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pbf", required=True, type=Path)
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--timezone", required=True, type=Path)
    parser.add_argument("--timezone-sha256", required=True)
    parser.add_argument("--jobs", type=int, default=4)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    print(build(args.pbf, args.sha256, args.timezone, args.timezone_sha256, args.output, args.jobs))


if __name__ == "__main__":
    main()
