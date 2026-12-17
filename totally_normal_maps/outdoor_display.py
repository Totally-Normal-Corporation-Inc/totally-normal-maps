"""Optional display files, independently pinned and isolated from area lookups."""
import gzip
import io
import json
import logging
import re
from pathlib import Path

from fastapi import HTTPException, Request, Response

from .display_packages import negotiate_encoding
from .outdoors import CREDIT, MAX_INDEX, MAX_TILE, N, ZOOM, encode, sha

LOG = logging.getLogger(__name__)
DIGEST = re.compile(r"[a-f0-9]{64}")


def read(path, limit, expected=None):
    if path.is_symlink() or not path.is_file():
        raise ValueError("Missing outdoor file")
    with path.open("rb") as stream:
        body = stream.read(limit + 1)
    if len(body) > limit or (expected and sha(body) != expected):
        raise ValueError("Invalid outdoor file")
    return body


class OutdoorRelease:
    def __init__(self, folder, version):
        self.version = version
        self.root = Path(folder)
        if not DIGEST.fullmatch(version) or self.root.is_symlink():
            raise ValueError("Invalid outdoor release pin")
        self.manifest = read(self.root / "manifest.json", 65536, version)
        data = json.loads(self.manifest)
        if data["schema"] != "outdoors.ca.v1" or data["zoom"] != ZOOM or data["attribution"] != CREDIT:
            raise ValueError("Unsupported outdoor format")
        if not DIGEST.fullmatch(data["index_sha256"]):
            raise ValueError("Missing index digest")
        self.index = read(self.root / "index.json", MAX_INDEX, data["index_sha256"])
        self.paths = {}
        for x, y, bikes, trails, digest in json.loads(self.index):
            if (any(type(i) is not int or i < 0 for i in (x, y, bikes, trails))
                    or x >= N or y >= N or not bikes + trails or not DIGEST.fullmatch(digest)
                    or (x, y) in self.paths):
                raise ValueError("Invalid tile index")
            path = self.root / "tiles" / str(ZOOM) / str(x) / f"{y}.geojson.gz"
            if any(p.is_symlink() for p in list(path.parents)[:3]):
                raise ValueError("Unexpected link")
            packed = read(path, MAX_TILE)
            with gzip.GzipFile(fileobj=io.BytesIO(packed)) as stream:
                body = stream.read(MAX_TILE + 1)
            if len(body) > MAX_TILE or sha(body) != digest:
                raise ValueError("Invalid tile")
            self.paths[x, y] = (path, sha(packed))
        if not self.paths or len(self.paths) != data["tiles"]:
            raise ValueError("Incomplete tile index")


def prepare(app, settings):
    app.state.outdoor = None
    app.state.outdoor_enabled = bool(settings.outdoor_release or settings.outdoor_sha256)
    if app.state.outdoor_enabled:
        try:
            app.state.outdoor = OutdoorRelease(settings.outdoor_release, settings.outdoor_sha256)
        except Exception:
            LOG.exception("Outdoor display release unavailable")


def register(app, etag_matches):
    def current(request, version=None):
        if request.query_params:
            raise HTTPException(422, "Unsupported query")
        if not app.state.outdoor_enabled:
            raise HTTPException(404, "Outdoors disabled")
        release = app.state.outdoor
        if release is None:
            raise HTTPException(503, "Outdoors unavailable")
        if version is not None and release.version != version:
            raise HTTPException(404, "Unknown outdoor release")
        return release

    def send(request, body, media="application/json", *, mutable=False, compressed=False):
        headers = {"ETag": f'"{sha(body)}"', "Cache-Control": "public, no-cache" if mutable else
                   "public, max-age=31536000, immutable"}
        if compressed:
            headers["Vary"] = "Accept-Encoding"
            if negotiate_encoding(request.headers.get("accept-encoding")) == "gzip":
                headers["Content-Encoding"] = "gzip"
            else:
                body = gzip.decompress(body)
                headers["ETag"] = f'"{sha(body)}"'
        if etag_matches(request.headers.get("if-none-match"), headers["ETag"]):
            return Response(status_code=304, headers=headers)
        headers["Content-Length"] = str(len(body))
        return Response(b"" if request.method == "HEAD" else body, headers=headers, media_type=media)

    @app.head("/outdoors/ca/current.json", include_in_schema=False)
    @app.get("/outdoors/ca/current.json", tags=["Outdoor display"])
    def outdoor_current(request: Request):
        return send(request, encode({"version": current(request).version}), mutable=True)

    @app.head("/outdoors/ca/{version}/manifest.json", include_in_schema=False)
    @app.get("/outdoors/ca/{version}/manifest.json", tags=["Outdoor display"])
    def outdoor_manifest(request: Request, version: str):
        return send(request, current(request, version).manifest)

    @app.head("/outdoors/ca/{version}/index.json", include_in_schema=False)
    @app.get("/outdoors/ca/{version}/index.json", tags=["Outdoor display"])
    def outdoor_index(request: Request, version: str):
        return send(request, current(request, version).index)

    @app.head("/outdoors/ca/{version}/tiles/{z}/{x}/{y}.geojson", include_in_schema=False)
    @app.get("/outdoors/ca/{version}/tiles/{z}/{x}/{y}.geojson", tags=["Outdoor display"],
             responses={200: {"content": {"application/geo+json": {}}}}, response_class=Response)
    def outdoor_tile(request: Request, version: str, z: int, x: int, y: int):
        entry = current(request, version).paths.get((x, y))
        if z != ZOOM or not entry:
            raise HTTPException(404, "Unknown tile")
        path, digest = entry
        try:
            data = read(path, MAX_TILE, digest)
        except (OSError, ValueError):
            LOG.exception("Outdoor tile unavailable")
            raise HTTPException(503, "Outdoor tile unavailable") from None
        return send(request, data, "application/geo+json", compressed=True)
