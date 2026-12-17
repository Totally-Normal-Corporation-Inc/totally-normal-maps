"""Internal, bounded routing API. One process, one warm actor, no user request log."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from datetime import datetime
import asyncio
import hmac
from math import asin, cos, radians, sin, sqrt
import re
from threading import BoundedSemaphore
from time import monotonic
from typing import Annotated, Literal

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from . import routing


class Point(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    lat: float = Field(ge=41, le=84, allow_inf_nan=False)
    lon: float = Field(ge=-142, le=-52, allow_inf_nan=False)


class Trip(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    origin: Point
    destinations: Annotated[list[Point], Field(min_length=1, max_length=5)]
    mode: Literal["bicycle", "pedestrian"] = "bicycle"
    preference: Literal["paths", "direct"] = "paths"
    language: Literal["en", "fr"] = "en"
    depart_at: str | None = None


def distance(a, b):
    lat1, lat2 = radians(a.lat), radians(b.lat)
    s = sin((lat1 - lat2) / 2) ** 2 + cos(lat1) * cos(lat2) * sin(radians(a.lon - b.lon) / 2) ** 2
    return 12742 * asin(sqrt(s))


def build_request(trip, matrix):
    if not matrix and len(trip.destinations) != 1:
        raise ValueError("One destination required")
    if any(distance(trip.origin, p) > (40 if matrix else 150) for p in trip.destinations):
        raise ValueError("Outside the supported trip length")
    origin = trip.origin.model_dump()
    targets = [p.model_dump() for p in trip.destinations]
    data = dict(units="kilometers", language="fr" if trip.language == "fr" else "en-US",
                costing=trip.mode)
    if trip.mode == "bicycle":
        data["costing_options"] = {"bicycle": {
            "bicycle_type": "Hybrid", "use_roads": 0.1 if trip.preference == "paths" else 0.85}}
    if trip.depart_at is not None:
        if matrix or not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d", trip.depart_at):
            raise ValueError("Invalid departure")
        datetime.fromisoformat(trip.depart_at)
        data["date_time"] = {"type": 1, "value": trip.depart_at}
    elif not matrix:
        data["date_time"] = {"type": 0}
    if matrix:
        data.update(sources=[origin], targets=targets)
    else:
        data["locations"] = [origin, *targets]
    return data


# A painted bike lane can still be on a road. These are estimates from edge
# use, not guarantees of separation, legality, accessibility or safety.
STREETS = {"road", "service_road", "turn_channel", "ramp", "living_street", "alley"}


def street_sections(engine, shape, options):
    """Return contiguous runs indexed into this exact route, or unknown."""
    query = dict(encoded_polyline=shape, shape_match="edge_walk", costing="bicycle",
                 costing_options=options["costing_options"],
                 filters={"action": "include", "attributes": [
                     "edge.begin_shape_index", "edge.end_shape_index", "edge.use", "edge.length"]})
    try:
        try:
            edges = engine.trace_attributes(query)["edges"]
        except (ValueError, RuntimeError):
            query["shape_match"] = "walk_or_snap"
            query["filters"]["attributes"].append("shape")
            trace = engine.trace_attributes(query)
            if trace.get("shape") != shape:
                return None
            edges = trace["edges"]
        if not edges:
            return None
        sections = []
        for edge in edges:
            if edge["use"] not in STREETS:
                continue
            first, last = edge["begin_shape_index"], edge["end_shape_index"]
            if last <= first:
                continue
            if not sections or sections[-1]["end"] != first:
                sections.append({"begin": first, "end": last, "metres": 0})
            sections[-1]["end"] = last
            sections[-1]["metres"] += round(edge["length"] * 1000)
        return sections
    except (KeyError, TypeError, IndexError, ValueError, RuntimeError, OverflowError):
        return None


def directions(engine, options):
    result = engine.route(options)
    legs = result.get("trip", {}).get("legs", [])
    if len(legs) == 1 and options["costing"] == "bicycle":
        result["streets"] = street_sections(engine, legs[0]["shape"], options)
    return result


NO_ROUTE = (170, 171, 172, 442)
MATRIX_SECONDS = 2.4


def estimates(engine, options, deadline):
    # This graph's native matrix ignores bicycle time restrictions. Use the
    # same current-departure algorithm as directions, without geometry tracing.
    options = options.copy()
    origin, = options.pop("sources")
    destinations = options.pop("targets")
    cells = []
    for i, target in enumerate(destinations):
        if monotonic() >= deadline:
            raise TimeoutError()
        query = dict(options, locations=[origin, target], directions_type="none", date_time={"type": 0})
        try:
            summary = engine.route(query)["trip"]["summary"]
        except (RuntimeError, ValueError) as exc:
            if getattr(exc, "code", None) not in NO_ROUTE:
                raise
            cells.append(dict(to_index=i, time=None, distance=None))
        else:
            cells.append(dict(to_index=i, time=summary["time"], distance=summary["length"]))
    return {"sources_to_targets": [cells]}


def create_app(engine, version, token):
    if len(token) < 32 or not token.isascii() or not routing.HEX.fullmatch(version):
        raise ValueError("Missing service token or version")
    # Never run a CPU-heavy native call inside the HTTP event loop. Reject overload.
    pool = ThreadPoolExecutor(max_workers=1)
    slots = BoundedSemaphore(2)

    @asynccontextmanager
    async def lifespan(_):
        try:
            yield
        finally:
            pool.shutdown(wait=False, cancel_futures=True)

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)

    @app.middleware("http")
    async def no_store(request: Request, call_next):
        response = await call_next(request)
        response.headers["Cache-Control"] = "private, no-store"
        return response

    @app.get("/readyz")
    async def ready():
        return {"ready": True, "version": version}

    @app.post("/route")
    @app.post("/matrix")
    async def calculate(request: Request):
        if not hmac.compare_digest(request.headers.get("authorization", "").encode(),
                                   ("Bearer " + token).encode()):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        if request.url.query or request.headers.get("content-type", "").split(";")[0] != "application/json":
            return JSONResponse({"error": "expected_json_body"}, status_code=400)
        matrix = request.url.path == "/matrix"
        body = bytearray()
        async for part in request.stream():
            if len(body) + len(part) > 4096:
                return JSONResponse({"error": "too_large"}, status_code=413)
            body.extend(part)
        try:
            options = build_request(Trip.model_validate_json(body), matrix)
        except (ValidationError, ValueError):
            return JSONResponse({"error": "invalid_trip"}, status_code=422)
        if not slots.acquire(blocking=False):
            return JSONResponse({"error": "busy"}, status_code=503, headers={"Retry-After": "1"})
        if matrix:
            future = pool.submit(estimates, engine, options, monotonic() + MATRIX_SECONDS)
        else:
            future = pool.submit(directions, engine, options)
        future.add_done_callback(lambda _: slots.release())
        try:
            result = await asyncio.wait_for(asyncio.wrap_future(future), timeout=MATRIX_SECONDS if matrix else 8)
        except TimeoutError:
            return JSONResponse({"error": "timeout"}, status_code=504)
        except (RuntimeError, ValueError) as exc:
            # Preserve neither user geometry nor native engine messages in error responses.
            if getattr(exc, "code", None) in NO_ROUTE:
                return JSONResponse({"error": "no_route"}, status_code=422)
            return JSONResponse({"error": "routing_failed"}, status_code=503)
        return {"version": version, "attribution": routing.CREDIT, "result": result}

    return app
