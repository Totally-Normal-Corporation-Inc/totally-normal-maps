"""Rehearse US image promotion and rollback at one disposable loopback endpoint."""
import argparse
from contextlib import contextmanager, ExitStack
import gzip
import hashlib
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import secrets
import subprocess
import tempfile
import threading
import time

from us_maps.deployment import read_pin
from us_maps.pilot import RELEASE_FORMAT, NATIONAL_FORMAT
from tools.check_container import docker


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def request(port, path, *, expected=200, token=None, pin=None, body=None, headers=None):
    h = {"Content-Type": "application/json", **(headers or {})}
    if token:
        h["Authorization"] = "Bearer " + token
    if pin:
        h["If-Match"] = f'"{pin}"'
    conn = HTTPConnection("127.0.0.1", port, timeout=12)
    try:
        conn.request("POST" if body is not None else "GET", path, json.dumps(body) if body is not None else None, h)
        r = conn.getresponse()
        data = r.read()
        require(r.status == expected, f"{path} returned {r.status}; expected {expected}")
        return data
    finally:
        conn.close()


class LocalRoute(BaseHTTPRequestHandler):
    """Fixture routing only to the selected container's loopback port."""
    def do_GET(self):
        upstream = HTTPConnection("127.0.0.1", self.server.upstream_port, timeout=12)
        try:
            body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            headers = {k: v for k, v in self.headers.items() if k.lower() not in {"host", "connection"}}
            upstream.request(self.command, self.path, body or None, headers)
            r = upstream.getresponse()
            data = r.read()
            self.send_response_only(r.status)
            for k, v in r.getheaders():
                if k.lower() not in {"connection", "transfer-encoding", "content-length"}:
                    self.send_header(k, v)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        finally:
            upstream.close()

    do_POST = do_GET

    def log_message(self, *args):
        pass


@contextmanager
def container(image, env, *, mount=None):
    mount_args = ["--mount", f"type=bind,source={mount},target=/opt/maps-us/dataset/manifest.json,readonly"] if mount else []
    cid = docker("run", "--detach", "--read-only", "--cap-drop=ALL", "--security-opt=no-new-privileges",
                 "--publish", "127.0.0.1::8000", "--env", "US_MAPS_API_TOKENS", "--env", "MAPS_API_TOKENS",
                 *mount_args, image, env=env)
    try:
        require(docker("inspect", "--format", "{{.Config.User}} {{.HostConfig.ReadonlyRootfs}}", cid)
                == "10001:10001 true", "Staging container requires read-only, non-root execution")
        yield cid
    finally:
        docker("rm", "--force", cid)


def ready_container(cid, pin):
    port = int(docker("port", cid, "8000/tcp").split(":")[-1])
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        state = docker("inspect", "--format", "{{.State.Status}} {{.State.Health.Status}}", cid)
        if state == "running healthy":
            verify_ready(port, pin)
            return port
        if state.split()[0] != "running":
            break
        time.sleep(.25)
    raise RuntimeError("Candidate failed its container readiness gate")


def verify_ready(port, pin):
    require(json.loads(request(port, "/readyz")) == {"status": "ready", "country": "US", "dataset_version": pin},
            "Wrong US readiness version")


def probe(port, pin, consumers, foreign, *, release_format):
    verify_ready(port, pin)
    summary_path = "/v1/datasets/current/summary"
    request(port, summary_path, expected=401)
    request(port, summary_path, expected=401, token=foreign)
    for token in consumers.values():
        def get(path, **kw):
            return request(port, path, token=token, pin=pin, **kw)
        summary = json.loads(get(summary_path))
        require(summary["dataset_version"] == pin and summary["country"] == "US", "Wrong US summary")
        scopes = summary["coverage_by_level"]["state"]
        require(len(scopes) == (51 if release_format == NATIONAL_FORMAT else 3), "Wrong jurisdiction coverage")
        display = release_format != RELEASE_FORMAT
        require(("place_display_package" in summary["operations"]) == display, "Wrong image capabilities")
        point = json.loads(get("/v1/lookup", body={"longitude": -77.05, "latitude": 38.8}))
        require(point["matches"]["place"] == ["us-place-5101000"] and point["dataset_version"] == pin,
                "Wrong Alexandria assignment")
        hartford = {"longitude": -72.675, "latitude": 41.764}
        if release_format == NATIONAL_FORMAT:
            found = json.loads(get("/v1/lookup", body=hartford))
            require(found["matches"]["county"] == ["us-county-09110"] and found["matches"]["place"] == ["us-place-0937000"],
                    "National image lacks the Hartford planning-region assignment")
        else:
            gap = json.loads(get("/v1/lookup", body=hartford, expected=409))
            require(gap["error"] == "coverage_incomplete" and not gap["coverage_complete"], "Pilot footprint differs")
        ids = []
        for offset in range(0, 400, 100):
            body = {"longitude": -76.76, "latitude": 38.55, "radius_m": 80000, "offset": offset, "limit": 100}
            page = json.loads(get("/v1/lookup/circle", body=body, headers={"If-Circle-Revision": "1"}))
            require(page["total"] == 400 and page["dataset_version"] == pin and page["coverage_complete"]
                    and page["next_offset"] == (offset + 100 if offset < 300 else None), "Incomplete US reach page")
            ids.extend(item["id"] for item in page["items"])
        require(ids == sorted(set(ids)) and len(ids) == 400 and "us-place-1150000" in ids, "Invalid US reach IDs")
        path = "/v1/areas/us-place-5101000/display-package"
        if display:
            descriptor = json.loads(get(path))
            reference = descriptor["geometry"]
            wire = get(reference["path"], headers={"Accept-Encoding": "gzip"})
            require(descriptor["requested_area_id"] == "us-place-5101000" and descriptor["dataset_version"] == pin
                    and reference["feature_count"] == 5 and hashlib.sha256(gzip.decompress(wire)).hexdigest() == reference["sha256"],
                    "Invalid US display delivery")
        else:
            get(path, expected=409)


def check_canada(client, pin, token, us_token):
    if client is None:
        return
    path = "/v1/datasets/current/summary"
    response = client.get(path, headers={"Authorization": "Bearer " + token, "If-Match": f'"{pin}"'})
    require(response.status_code == 200 and response.json()["dataset_version"] == pin, "Canadian baseline changed")
    require(client.get(path, headers={"Authorization": "Bearer " + us_token}).status_code == 401,
            "US key accepted by Canadian fixture")


def rehearse(previous_image, current_image, canada_dataset=None):
    records = {s: read_pin(s) for s in ("previous", "current")}
    pins = {s: record["manifest_sha256"] for s, record in records.items()}
    images = {s: docker("image", "inspect", "--format", "{{.Id}}", image)
              for s, image in (("previous", previous_image), ("current", current_image))}
    require(images["current"] != images["previous"], "Distinct candidate and rollback images required")
    consumers = {name: secrets.token_urlsafe(32) for name in ("first", "second")}
    foreign = secrets.token_urlsafe(32)
    env = {**os.environ, "US_MAPS_API_TOKENS": json.dumps(consumers), "MAPS_API_TOKENS": json.dumps({"ca": foreign})}
    with ExitStack() as stack:
        client, canada_pin = None, None
        if canada_dataset is not None:
            from fastapi.testclient import TestClient
            from totally_normal_maps.api import Settings, create_app
            canada_pin = json.loads((Path(__file__).resolve().parents[1] / "dataset.lock.json").read_text())["manifest_sha256"]
            client = stack.enter_context(TestClient(create_app(Settings(dataset=canada_dataset, manifest_sha256=canada_pin,
                                            mode="production", tokens={"ca-staging": foreign}, allowed_hosts=("testserver",)))))
        check_canada(client, canada_pin, foreign, consumers["first"])
        old = stack.enter_context(container(images["previous"], env))
        previous = ready_container(old, pins["previous"])
        server = stack.enter_context(ThreadingHTTPServer(("127.0.0.1", 0), LocalRoute))
        server.upstream_port = previous
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        stack.callback(thread.join, 5)
        stack.callback(server.shutdown)
        endpoint = server.server_port
        probe(endpoint, pins["previous"], consumers, foreign, release_format=records["previous"]["format"])

        # Mount the previous manifest into an expendable candidate. Both original
        # images and the old serving container retain their immutable files.
        with tempfile.TemporaryDirectory() as scratch:
            mismatch = Path(scratch).resolve() / "manifest.json"
            mismatch.write_text(docker("exec", old, "cat", "/opt/maps-us/dataset/manifest.json") + "\n")
            with container(images["current"], env, mount=mismatch) as bad:
                deadline = time.monotonic() + 45
                while docker("inspect", "--format", "{{.State.Running}}", bad) == "true":
                    verify_ready(endpoint, pins["previous"])
                    require(time.monotonic() < deadline, "Rejected candidate did not exit")
                    time.sleep(.2)
                require(docker("inspect", "--format", "{{.State.ExitCode}}", bad) != "0" and
                        "Dataset version differs from pin" in docker("logs", bad, stderr=subprocess.STDOUT),
                        "Candidate did not fail closed on the injected pin mismatch")
        probe(endpoint, pins["previous"], consumers, foreign, release_format=records["previous"]["format"])
        new = stack.enter_context(container(images["current"], env))
        current = ready_container(new, pins["current"])
        probe(current, pins["current"], consumers, foreign, release_format=records["current"]["format"])
        server.upstream_port = current
        probe(endpoint, pins["current"], consumers, foreign, release_format=records["current"]["format"])
        request(endpoint, "/v1/datasets/current/summary", token=consumers["first"], pin=pins["previous"], expected=412)
        verify_ready(previous, pins["previous"])
        server.upstream_port = previous
        probe(endpoint, pins["previous"], consumers, foreign, release_format=records["previous"]["format"])
        request(endpoint, "/v1/datasets/current/summary", token=consumers["second"], pin=pins["current"], expected=412)
        check_canada(client, canada_pin, foreign, consumers["first"])
    return {"scope": "loopback-container-staging", "images": images, "dataset_versions": pins,
            "sequence": ["previous", "rejected_manifest_mismatch", "current", "rolled_back_to_previous"],
            "authenticated_consumers": len(consumers), "canadian_dataset_verified": canada_pin}


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--previous-image", required=True)
    p.add_argument("--current-image", required=True)
    p.add_argument("--canada-dataset", type=Path)
    args = p.parse_args()
    print(json.dumps(rehearse(args.previous_image, args.current_image, args.canada_dataset), indent=2))
