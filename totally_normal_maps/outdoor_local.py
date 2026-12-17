"""Serve just the verified public Outside endpoints for local client development."""
import argparse

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
import uvicorn

from .outdoor_display import OutdoorRelease, register


def create_app(folder, version, origins=()):
    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)
    app.state.outdoor = OutdoorRelease(folder, version)
    app.state.outdoor_enabled = True
    app.add_middleware(CORSMiddleware, allow_origins=list(origins), allow_methods=["GET", "HEAD"])
    register(app, lambda header, tag: header == tag)
    return app


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder")
    parser.add_argument("version")
    parser.add_argument("--origin", action="append", default=[])
    parser.add_argument("--port", type=int, default=8092)
    args = parser.parse_args()
    uvicorn.run(create_app(args.folder, args.version, args.origin), host="127.0.0.1",
                port=args.port, access_log=False)
