"""Measure one fresh national US API worker using authenticated in-process HTTP."""
import argparse
import json
import math
from pathlib import Path
import resource
import secrets
import statistics
import time

from fastapi.testclient import TestClient

from totally_normal_maps.api import Settings
from totally_normal_maps.catalogue import sha256
from us_maps.api import create_app


def measure(directory):
    version = sha256(directory / "manifest.json")
    token = secrets.token_urlsafe(32)
    settings = Settings(dataset=directory, manifest_sha256=version, tokens={"measurement": token},
                        allowed_hosts=("testserver",))
    app = create_app(settings)
    started = time.perf_counter()
    with TestClient(app) as client:
        startup = time.perf_counter() - started
        startup_rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        client.headers.update({"Authorization": "Bearer " + token, "If-Match": f'"{version}"'})
        samples = {}
        for name, url, body in (
            ("Alexandria point", "/v1/lookup", {"longitude": -77.05, "latitude": 38.8}),
            ("Aleutians West point", "/v1/lookup", {"longitude": 173.186, "latitude": 52.82}),
            ("Hughesville 80 km", "/v1/lookup/circle", {"longitude": -76.76, "latitude": 38.55, "radius_m": 80000}),
            ("Carroll County 80 km", "/v1/lookup/circle", {"longitude": -77.30, "latitude": 39.62, "radius_m": 80000}),
        ):
            times = []
            for _ in range(21):
                start = time.perf_counter()
                client.post(url, json=body).raise_for_status()
                times.append(1000 * (time.perf_counter() - start))
            first, warm = times[0], sorted(times[1:])
            samples[name] = {"first_ms": first, "median_ms": statistics.median(warm),
                             "p95_ms": warm[math.ceil(.95 * len(warm)) - 1]}
    return {"dataset_version": version, "startup_seconds": startup, "startup_peak_kib": startup_rss,
            "final_peak_kib": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss, "timings": samples}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    print(json.dumps(measure(parser.parse_args().directory), indent=2))
