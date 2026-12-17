"""Read-only Canadian routing graph format, engine configuration and acceptance trips."""
from datetime import datetime
import gzip
import hashlib
import importlib.metadata
import json
import math
import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile

ENGINE = "3.9.3"
SCHEMA = "routing.ca.v1"
CREDIT = "© OpenStreetMap contributors · ODbL 1.0 · https://www.openstreetmap.org/copyright"
ARCHIVES = {"graph.tar.gz": 8 << 30, "outdoors.tar.gz": 512 << 20}
GRAPH_LIMIT = 16 << 30
HEX = re.compile("[a-f0-9]{64}")
# Public downtown test points, one pair per province/territory plus a river crossing.
PROBES = {
    "AB": (51.046, -114.070, 51.049, -114.063),
    "BC": (49.283, -123.121, 49.275, -123.121),
    "MB": (49.895, -97.141, 49.889, -97.134),
    "NB": (45.963, -66.646, 45.959, -66.639),
    "NL": (47.561, -52.712, 47.566, -52.703),
    "NS": (44.648, -63.574, 44.643, -63.577),
    "NT": (62.454, -114.372, 62.450, -114.381),
    "NU": (63.747, -68.517, 63.751, -68.522),
    "ON": (43.654, -79.384, 43.645, -79.384),
    "PE": (46.234, -63.128, 46.239, -63.126),
    "QC": (45.505, -73.570, 45.513, -73.565),
    "SK": (50.449, -104.614, 50.444, -104.606),
    "YT": (60.720, -135.055, 60.724, -135.059),
    "QC-ON": (45.4190325, -75.7494534, 45.42333, -75.696695),
}


def encode(data):
    return json.dumps(data, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def sha(data):
    return hashlib.sha256(data).hexdigest()


def metadata(path):
    with Path(path).open("rb") as src:
        return {"bytes": Path(path).stat().st_size,
                "sha256": hashlib.file_digest(src, "sha256").hexdigest()}


def check_file(path, digest, limit):
    if (not HEX.fullmatch(digest) or path.is_symlink() or not path.is_file()
            or not 0 < path.stat().st_size <= limit or metadata(path)["sha256"] != digest):
        raise ValueError("File size or checksum mismatch")


def check_archive(path, spec):
    check_file(path, spec["sha256"], spec["bytes"])
    if path.stat().st_size != spec["bytes"]:
        raise ValueError("Incorrect archive length")


def read_manifest(body, pin):
    if len(body) > 65536 or not HEX.fullmatch(pin) or sha(body) != pin:
        raise ValueError("Invalid routing pin")
    info = json.loads(body)
    if (info["schema"] != SCHEMA or info["engine"] != ENGINE or info["attribution"] != CREDIT
            or set(info["files"]) != ARCHIVES.keys()
            or datetime.fromisoformat(info["source_timestamp"]).tzinfo is None
            or set(info["probes_km"]) != PROBES.keys()
            or not all(math.isfinite(v) and 0 < v <= 25 for v in info["probes_km"].values())
            or not all(HEX.fullmatch(info[k]) for k in ("display", "source_sha256", "timezone_sha256"))):
        raise ValueError("Invalid routing release")
    for name, limit in {**ARCHIVES, "graph": GRAPH_LIMIT}.items():
        entry = info["graph"] if name == "graph" else info["files"][name]
        if (type(entry["bytes"]) is not int or not 0 < entry["bytes"] <= limit
                or not HEX.fullmatch(entry["sha256"])):
            raise ValueError("Invalid archive descriptor")
    return info


def _discard_written_pages(file, offset):
    # A cold install should not keep the whole tar in a small Linux cgroup.
    # Only streaming writes need this hint. Normal reads keep the hot tiles.
    if hasattr(os, "posix_fadvise") and hasattr(os, "POSIX_FADV_DONTNEED"):
        file.flush()
        os.fsync(file.fileno())
        try:
            os.posix_fadvise(file.fileno(), offset, file.tell() - offset, os.POSIX_FADV_DONTNEED)
        except OSError:
            pass  # Filesystem advice is optional.
    return file.tell()


def unpack_graph(folder, pin, destination):
    """The tar is memory mapped directly. Never extract its members into the filesystem."""
    root, target = Path(folder), Path(destination)
    with (root / "manifest.json").open("rb") as manifest:
        info = read_manifest(manifest.read(65537), pin)
    descriptor = info["files"]["graph.tar.gz"]
    source = root / "graph.tar.gz"
    check_archive(source, descriptor)
    remaining = info["graph"]["bytes"]
    digest = hashlib.sha256()
    with NamedTemporaryFile(dir=target.parent, delete_on_close=False) as dst:
        flushed = 0
        with gzip.open(source, "rb") as src:
            while chunk := src.read(min(remaining + 1, 1 << 20)):
                remaining -= len(chunk)
                if remaining < 0:
                    raise ValueError("Oversized graph")
                digest.update(chunk)
                dst.write(chunk)
                if dst.tell() - flushed >= 128 << 20 or remaining == 0:
                    flushed = _discard_written_pages(dst, flushed)
        if remaining or digest.hexdigest() != info["graph"]["sha256"]:
            raise ValueError("Invalid graph")
        dst.close()
        target.hardlink_to(dst.name)
    return info


def actor(archive):
    import valhalla

    if importlib.metadata.version("pyvalhalla") != ENGINE:
        raise ValueError("Routing engine version mismatch")
    cfg = valhalla.get_config(tile_extract=Path(archive), tile_dir="")
    cfg["mjolnir"].update(max_cache_size=128 << 20, use_lru_mem_cache=True,
                           lru_mem_cache_hard_control=True, concurrency=1)
    return valhalla.Actor(cfg)


def probe(engine):
    distances = {}
    for region, (lat, lon, lat2, lon2) in PROBES.items():
        req = {"locations": [{"lat": lat, "lon": lon}, {"lat": lat2, "lon": lon2}],
               "costing": "bicycle", "units": "kilometers",
               "date_time": {"type": 1, "value": "2027-07-10T10:00"}}
        try:
            trip = engine.route(req)["trip"]
            length = trip["summary"]["length"]
            if not trip["legs"][0]["shape"] or not 0.05 < length <= 25:
                raise ValueError("Missing or implausible route")
        except Exception as exc:
            raise ValueError(f"Canadian routing check failed in {region}") from exc
        distances[region] = length
    return distances


def unpack_display(folder, pin, output):
    """Install the exact companion layer to a new directory, without archive extraction."""
    import tarfile
    from tempfile import TemporaryDirectory
    from .outdoor_display import OutdoorRelease

    root, output = Path(folder), Path(output)
    with (root / "manifest.json").open("rb") as stream:
        info = read_manifest(stream.read(65537), pin)
    packed = root / "outdoors.tar.gz"
    spec = info["files"][packed.name]
    check_archive(packed, spec)
    output.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=output) as temp:
        layer = Path(temp) / "layer"
        layer.mkdir()
        count = total = 0
        with tarfile.open(packed, mode="r|gz") as archive:
            for count, item in enumerate(archive, 1):
                total += item.size
                if (count > 50000 or total > 512 << 20 or not item.isreg()
                        or not 0 < item.size <= 64 << 20 or item.sparse is not None
                        or not re.fullmatch(r"(?:manifest\.json|index\.json|candidates\.ndjson|tiles/12/[0-9]{1,4}/[0-9]{1,4}\.geojson\.gz)", item.name)):
                    raise ValueError("Unexpected outdoor archive entry")
                path = layer / item.name
                path.parent.mkdir(parents=True, exist_ok=True)
                with archive.extractfile(item) as src, path.open("xb") as dst:
                    dst.write(src.read())
        release = OutdoorRelease(layer, info["display"])
        expected = json.loads(release.manifest)
        check_file(layer / "candidates.ndjson", expected["candidates_sha256"], 64 << 20)
        if info["counts"] != expected["counts"] or len(release.paths) + 3 != count:
            raise ValueError("Outdoor inventory mismatch")
        if [(s["sha256"], s["stamp"]) for s in expected["sources"]] != [
                (info["source_sha256"], info["source_timestamp"])]:
            raise ValueError("Different sources for routes and display")
        dest = output / info["display"]
        layer.rename(dest)
        return dest
