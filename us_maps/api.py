"""Local HTTP entry point for the independently pinned US releases."""
import argparse
from contextlib import asynccontextmanager
import hashlib
import json
import logging
import os
from pathlib import Path
from typing import Annotated, Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.security import HTTPBearer
from pydantic import BaseModel

from totally_normal_maps.api import (AccessMiddleware, PointInput, Settings, display_artifact_response,
                                     display_descriptor_response, add_cover_routes, cover_settings, prepare_covers)
from totally_normal_maps.catalogue import CatalogueError
from totally_normal_maps.circle import CircleUnavailable, IDPage, MAX_RESPONSE_BYTES
from totally_normal_maps.display_packages import PackageError
from totally_normal_maps.population import encoded
from .catalogue import Area, AreaDetail, CataloguePage, Group, GroupKind, Level
from .display import Descriptor
from .lookup import Incomplete, PlaceCircle, PlaceIDsCircle, PlaceQuery, REVISION, USLookup
from .verify import VerifyRequest, VerifyResult, verify_points


class DisplayGroup(BaseModel):
    id: str
    place_ids: list[str]


class CatalogueSource(BaseModel):
    source: str
    url: str
    boundary_date: str


class PilotSummary(BaseModel):
    country: Literal["US"]
    dataset_version: str
    previous_version: str | None
    changed_states: list[str] | None
    contract_revision: int
    boundary_date: str
    source: str
    attribution: str
    layer: Literal["census"]
    coverage_by_level: dict[str, list[str]]
    area_counts_by_statefp: dict[str, dict[str, int]] | None = None
    operations: dict[str, int]
    display_group: DisplayGroup | None = None
    catalogue_version: str
    links: dict[str, str]
    cbsa_source: CatalogueSource | None = None


class LevelIDs(BaseModel):
    state: list[str]
    county: list[str]
    place: list[str]


class PointResult(BaseModel):
    dataset_version: str
    representation_revision: Literal[1]
    matches: LevelIDs


class PlaceItem(BaseModel):
    id: str
    level: Literal["place"]


class ReachEnvelope(BaseModel):
    dataset_version: str
    representation_revision: Literal[1]
    coverage_complete: Literal[True]
    query: PlaceQuery


class ReachIDs(ReachEnvelope, IDPage):
    pass


class ReachResult(ReachEnvelope):
    offset: int
    limit: int
    total: int
    next_offset: int | None
    items: list[PlaceItem]


class CoverageError(BaseModel):
    error: Literal["coverage_incomplete"]
    reason: Literal["outside_pilot_coverage", "uncertain_place_geometry"]
    affected_state_ids: list[str]
    dataset_version: str
    representation_revision: Literal[1]
    coverage_complete: Literal[False]


def create_app(settings, *, root_path=""):
    if root_path not in ("", "/us"):
        raise ValueError("US Maps root path must be empty or /us")
    if not settings.tokens or not settings.manifest_sha256:
        raise ValueError("US Maps requires its own tokens and a pinned release")

    @asynccontextmanager
    async def lifespan(app):
        app.state.dataset = USLookup(settings.dataset, settings.manifest_sha256, root_path=root_path)
        await prepare_covers(app, settings, app.state.dataset.catalogue.areas, municipal_level="place")
        try:
            yield
        finally:
            del app.state.area_links
            del app.state.covers
            del app.state.dataset

    app = FastAPI(title="US Maps", version="1", lifespan=lifespan, root_path=root_path,
                  redirect_slashes=not root_path)
    app.add_middleware(AccessMiddleware, settings=settings)

    # AccessMiddleware authenticates before routing, including validation errors.
    bearer = HTTPBearer(auto_error=False)

    def pinned_dataset(request: Request, if_match: Annotated[str | None, Header()] = None):
        if len(request.headers.getlist("If-Match")) > 1:
            raise HTTPException(422, "Unexpected query parameters or repeated precondition.")
        data = request.app.state.dataset
        if if_match is not None and if_match != f'"{data.version}"':
            raise HTTPException(412, "Dataset version differs.")
        return data

    def dataset(request: Request, data=Depends(pinned_dataset)):
        if request.query_params:
            raise HTTPException(422, "Unexpected query parameters.")
        return data

    @app.exception_handler(PackageError)
    async def package_error(request, exc):
        if exc.status == 503:
            logging.getLogger(__name__).error("Display artifact unavailable for US release %s",
                                              request.app.state.dataset.version, exc_info=exc)
        return JSONResponse({"error": exc.code}, status_code=exc.status, headers={"Cache-Control": "private, no-store"})

    @app.exception_handler(RequestValidationError)
    async def invalid(request, exc):
        return JSONResponse({"error": "invalid_request"}, status_code=422)

    @app.exception_handler(CatalogueError)
    async def invalid_selection(request, exc):
        return JSONResponse({"error": str(exc)}, status_code=422)

    @app.exception_handler(Incomplete)
    async def incomplete(request, exc):
        return JSONResponse({"error": "coverage_incomplete", "reason": exc.reason, "affected_state_ids": exc.states,
                             "dataset_version": request.app.state.dataset.version, "representation_revision": REVISION,
                             "coverage_complete": False}, status_code=409)

    @app.exception_handler(CircleUnavailable)
    async def budget_exceeded(request, exc):
        return JSONResponse({"error": exc.code, "dataset_version": request.app.state.dataset.version,
                             "representation_revision": REVISION}, status_code=503, headers={"Retry-After": "5"})

    @app.exception_handler(Exception)
    async def service_error(request, exc):
        # Starlette re-raises unexpected exceptions for the ASGI server's traceback.
        return JSONResponse({"error": "service_unavailable"}, status_code=503,
                            headers={"Cache-Control": "no-store", "Retry-After": "5"})

    @app.get("/healthz")
    def health():
        return JSONResponse({"status": "ok"}, headers={"Cache-Control": "no-store"})

    @app.get("/readyz")
    def ready(request: Request):
        data = getattr(request.app.state, "dataset", None)
        if data is None or not data.is_ready():
            return JSONResponse({"status": "not_ready"}, status_code=503, headers={"Cache-Control": "no-store"})
        return JSONResponse({"status": "ready", "country": "US", "dataset_version": data.version},
                            headers={"Cache-Control": "no-store"})

    protected = [Depends(bearer)]
    add_cover_routes(app, settings, pinned_dataset, dependencies=protected)
    errors = {409: {"model": CoverageError}, 412: {"description": "Stale precondition"},
              503: {"description": "Calculation or service unavailable"}}

    def catalogue(request: Request, data=Depends(pinned_dataset),
                  if_catalogue_version: Annotated[str | None, Header()] = None):
        if len(request.headers.getlist("If-Catalogue-Version")) > 1:
            raise PackageError(422, "repeated_precondition")
        if if_catalogue_version is not None and if_catalogue_version != data.catalogue.version:
            raise PackageError(412, "catalogue_version_mismatch")
        return data.catalogue

    def page_parameters(request, allowed, offset):
        keys = request.query_params
        if set(keys) - allowed or any(len(keys.getlist(k)) != 1 or not keys[k].strip() for k in keys):
            raise PackageError(422, "unsupported_parameter")
        if offset and "If-Match" not in request.headers:
            raise PackageError(428, "dataset_pin_required")

    def catalogue_response(request, body):
        return display_descriptor_response(request, body, '"' + hashlib.sha256(body).hexdigest() + '"')

    catalogue_errors = {304: {"description": "Representation unchanged"}, 404: {"description": "Unknown area"},
                        412: {"description": "Stale dataset or catalogue pin"},
                        428: {"description": "Continuation requires If-Match"}}

    @app.head("/v1/areas", dependencies=protected, response_model=CataloguePage[Area])
    @app.get("/v1/areas", dependencies=protected, response_model=CataloguePage[Area], responses=catalogue_errors)
    def areas(request: Request, level: Level | None = None, kind: str | None = Query(None, min_length=1, max_length=80),
              q: str | None = Query(None, min_length=1, max_length=120), layer: Literal["census"] = "census",
              search_mode: Literal["catalogue", "ranked"] = "catalogue",
              parent_id: str | None = Query(None, min_length=1, max_length=100),
              within_id: str | None = Query(None, min_length=1, max_length=100),
              offset: int = Query(0, ge=0, le=100_000), limit: int = Query(100, ge=1, le=500),
              cat=Depends(catalogue)):
        page_parameters(request, {"level", "kind", "q", "layer", "parent_id", "within_id",
                                  "offset", "limit", "search_mode"}, offset)
        ranked = q and search_mode == "ranked"
        matches = cat.area_ids(None if ranked else q, level, kind, parent_id, within_id)
        if ranked:
            matches = cat.name_index.ranked(matches, q)
        return catalogue_response(request, cat.page(cat.areas, matches, offset, limit))

    @app.head("/v1/areas/{area_id}", dependencies=protected, response_model=AreaDetail)
    @app.get("/v1/areas/{area_id}", dependencies=protected, response_model=AreaDetail, responses=catalogue_errors)
    def area(area_id: str, request: Request, cat=Depends(catalogue)):
        page_parameters(request, set(), 0)
        return catalogue_response(request, encoded(dict(dataset_version=cat.dataset_version, catalogue_version=cat.version,
                                                        area=cat.area(area_id))))

    @app.head("/v1/display-groups/", dependencies=protected, response_model=CataloguePage[Group])
    @app.get("/v1/display-groups/", dependencies=protected, response_model=CataloguePage[Group],
             responses=catalogue_errors)
    def groups(request: Request, kind: GroupKind | None = None, state_id: str | None = Query(None, min_length=1, max_length=100),
               q: str | None = Query(None, min_length=1, max_length=120),
               offset: int = Query(0, ge=0, le=100_000), limit: int = Query(10, ge=1, le=25), cat=Depends(catalogue)):
        page_parameters(request, {"q", "kind", "state_id", "offset", "limit"}, offset)
        matches = cat.group_ids(q, kind, state_id)
        return catalogue_response(request, cat.page(cat.groups, matches, offset, limit))

    @app.get("/v1/datasets/current/summary", dependencies=protected, response_model_exclude_unset=True)
    def summary(data=Depends(dataset)) -> PilotSummary:
        return data.summary

    @app.post("/v1/lookup", dependencies=protected, responses=errors)
    def lookup(point: PointInput, data=Depends(dataset)) -> PointResult:
        return data.point(point.longitude, point.latitude)

    def verify_dataset(request: Request):
        pin = request.headers.get("If-Match")
        if pin is None:
            raise HTTPException(428, "Verification requires a quoted US dataset version.")
        return dataset(request, pinned_dataset(request, pin))

    @app.post("/v1/lookup/verify", dependencies=protected, response_model_exclude_unset=True,
              openapi_extra={"parameters": [{"name": "If-Match", "in": "header", "required": True,
                                             "schema": {"type": "string"}, "description": "Quoted US dataset version"}]},
              responses={412: {"description": "Stale dataset pin"}, 428: {"description": "If-Match required"},
                         429: {"description": "Request quota or verify concurrency limit reached"}})
    def verify(body: VerifyRequest, data=Depends(verify_dataset)) -> VerifyResult:
        return verify_points(data, body.points)

    @app.post("/v1/lookup/circle", dependencies=protected, response_model=ReachResult | ReachIDs,
              responses={**errors, 428: {"description": "Continuation requires If-Match"}})
    def circle(body: PlaceCircle | PlaceIDsCircle, request: Request, data=Depends(dataset),
               if_circle_revision: Annotated[str | None, Header()] = None):
        if len(request.headers.getlist("If-Circle-Revision")) > 1:
            raise HTTPException(422, "Repeated circle revision header.")
        if if_circle_revision is not None and if_circle_revision != str(REVISION):
            raise HTTPException(412, "Circle calculation revision differs.")
        if body.offset and "If-Match" not in request.headers:
            raise HTTPException(428, "Continuation requires a quoted US dataset version.")
        result = data.circle(body)
        if isinstance(body, PlaceIDsCircle):
            payload = ReachIDs.model_validate(result).model_dump_json().encode()
            if len(payload) > MAX_RESPONSE_BYTES:
                raise CircleUnavailable("circle_response_too_large")
            return Response(payload, media_type="application/json")
        return result

    descriptor_path = "/v1/areas/{area_id}/display-package"
    display_errors = {304: {"description": "Representation unchanged"}, 401: {"description": "Bearer token required"},
                      404: {"description": "Unknown area or artifact"}, 412: {"description": "Stale dataset pin"},
                      429: {"description": "Request limit reached"}, 503: {"description": "File unavailable"}}

    @app.get(descriptor_path, dependencies=protected, response_model=Descriptor,
             responses={**display_errors, 409: {"description": "Place has no prepared package"}})
    @app.head(descriptor_path, dependencies=protected, response_model=Descriptor)
    def descriptor(area_id: str, request: Request, layer: Literal["census"] = "census", data=Depends(pinned_dataset)):
        if set(request.query_params) - {"layer"} or len(request.query_params.getlist("layer")) > 1:
            raise PackageError(422, "unsupported_parameter")
        if data.catalogue.area(area_id)["level"] != "place":
            raise PackageError(422, "unsupported_root")
        if not data.packages or area_id not in data.packages.responses:
            raise PackageError(409, "package_not_built")
        return display_descriptor_response(request, *data.packages.responses[area_id])

    artifact_path = "/v1/display-packages/{geometry_sha256}.geojson"

    @app.get(artifact_path, dependencies=protected, response_class=FileResponse,
             responses={**display_errors, 200: {"content": {"application/geo+json": {}}},
                        406: {"description": "Unsupported content encoding"}})
    @app.head(artifact_path, dependencies=protected, response_class=FileResponse)
    def artifact(geometry_sha256: str, request: Request, data=Depends(dataset)):
        if not data.packages:
            raise PackageError(404, "unknown_artifact")
        return display_artifact_response(request, data.packages, geometry_sha256)

    return app


def main():
    import uvicorn
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--version", required=True, help="Expected US manifest SHA-256")
    parser.add_argument("--port", type=int, default=8011)
    args = parser.parse_args()
    try:
        tokens = json.loads(os.environ.get("US_MAPS_API_TOKENS", "{}"))
        app = create_app(Settings(dataset=args.directory, manifest_sha256=args.version, tokens=tokens,
                                  **cover_settings('US_MAPS')),
                         root_path=os.environ.get("US_MAPS_ROOT_PATH", ""))
    except ValueError as exc:
        parser.exit(2, f"Invalid US Maps configuration: {exc}\n")
    uvicorn.run(app, host="127.0.0.1", port=args.port, access_log=False, proxy_headers=False)


if __name__ == "__main__":
    main()
