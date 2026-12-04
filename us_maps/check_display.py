"""Check all five US selections and measure authenticated loopback HTTP delivery."""
import argparse
from collections import defaultdict
from contextlib import contextmanager
import gzip
import hashlib
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import platform
import secrets
import socket
import threading
import time

import uvicorn

from tools.check_display_packages import summary
from totally_normal_maps.api import Settings
from . import display
from .api import create_app


@contextmanager
def local_server(directory, version, token):
    settings = Settings(dataset=directory, manifest_sha256=version, tokens={"benchmark": token})
    app = create_app(settings)
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        server = uvicorn.Server(uvicorn.Config(app, access_log=False, proxy_headers=False, log_level="error"))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 30
            while not server.started:
                if not thread.is_alive() or time.monotonic() > deadline:
                    raise RuntimeError("Local display benchmark failed to start")
                time.sleep(.01)
            yield listener.getsockname()[1]
        finally:
            server.should_exit = True
            thread.join(timeout=30)


def run(directory, version, samples):
    token = secrets.token_urlsafe(32)
    headers = {"Authorization": "Bearer " + token, "If-Match": f'"{version}"', "Accept-Encoding": "gzip"}
    timings = defaultdict(list)
    selections = {}
    for i in range(samples):
        with local_server(directory, version, token) as port:
            def get(path, series=None):
                connection = HTTPConnection("127.0.0.1", port, timeout=10)
                try:
                    start = time.perf_counter()
                    connection.request("GET", path, headers=headers)
                    response = connection.getresponse()
                    if response.status != 200 or response.getheader("X-Maps-Dataset-Version") != version:
                        raise ValueError(f"Unexpected HTTP response: {response.status}")
                    first = response.read(1)
                    first_byte = time.perf_counter() - start
                    body = first + response.read()
                    if series:
                        timings[series + "_first_byte"].append(first_byte)
                        timings[series + "_complete"].append(time.perf_counter() - start)
                    return body
                finally:
                    connection.close()

            uid = display.MEMBERS[i % len(display.MEMBERS)]
            path = f"/v1/areas/{uid}/display-package"
            doc = json.loads(get(path, "cold_descriptor"))
            geometry = doc["geometry"]
            if hasattr(os, "posix_fadvise"):
                with (directory / display.GZIP).open("rb") as stream:
                    os.posix_fadvise(stream.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)
            wire = get(geometry["path"], "cold_gzip")
            if json.loads(get(path, "warm_descriptor")) != doc or get(geometry["path"], "warm_gzip") != wire:
                raise ValueError("Cold and warm representations differ")
            raw = gzip.decompress(wire)
            if (hashlib.sha256(raw).hexdigest() != geometry["sha256"] or len(raw) != geometry["decoded_bytes"]
                    or len(wire) != geometry["encodings"]["gzip"]["bytes"]):
                raise ValueError("Wire representations do not match descriptor")
            if i == 0:
                artifact = json.loads(raw)
                bounds = {f["id"]: f["bbox"] for f in artifact["features"]}
                if list(bounds) != list(display.MEMBERS) or len(set(map(tuple, bounds.values()))) != len(bounds):
                    raise ValueError("Expected a distinct display focus for every roster member")
                for member in display.MEMBERS:
                    data = get(f"/v1/areas/{member}/display-package")
                    d = json.loads(data)
                    if (d["requested_area_id"] != member or d["viewport_bbox"] != bounds[member]
                            or d["geometry"] != geometry or d["dataset_version"] != version):
                        raise ValueError(f"Invalid shared selection: {member}")
                    selections[member] = {"descriptor_bytes": len(data), "focus_bbox": bounds[member]}
    return {"dataset_version": version, "geometry": geometry, "selections": selections, "samples_per_series": samples,
            "python": platform.python_version(), "platform": platform.platform(),
            "advisory_file_eviction": hasattr(os, "posix_fadvise"),
            "times": {key: summary(values) for key, values in timings.items()}}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--version", required=True)
    parser.add_argument("--samples", type=int, choices=range(1, 51), default=10)
    args = parser.parse_args()
    print(json.dumps(run(args.directory, args.version, args.samples), indent=2))
