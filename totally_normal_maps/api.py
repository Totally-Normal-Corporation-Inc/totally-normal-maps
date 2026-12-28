"""Read-only versioned HTTP API. No consumer database or cloud write credentials."""
import asyncio
from collections import OrderedDict
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
import hashlib
import ipaddress
import json
import logging
import os
from pathlib import Path
import re
import secrets
import time
from typing import Annotated, Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response

from . import outdoor_display
from .display_packages import Descriptor as DisplayDescriptor, PackageError, negotiate_encoding
from .display_groups import DisplayGroupPage, GroupPageError
from .web_security import MAP_CSP
from pydantic import BaseModel, ConfigDict, Field
from starlette._utils import get_route_path
from starlette.middleware.cors import CORSMiddleware
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .catalogue import CatalogueError
from .area_links import LinkPage, load_links
from .cover_catalogue import CoverCatalogue, load_catalogue
from .dataset import Dataset
from .population import Population, Unavailable, metadata as population_metadata, metadata_page as population_page
from .circle import (CircleIndex, CircleInput, CircleResult, CircleIDsInput, CircleIDsResult,
                     CircleIncomplete, CircleUnavailable,
                     REVISION as CIRCLE_REVISION, MAX_RESPONSE_BYTES as CIRCLE_RESPONSE_BYTES)
from .reference import (ReferenceIndex, ReferenceError, Summary, Page, CoverageItem,
                        SourceItem, EditionItem, EvidenceItem)

LOG = logging.getLogger('totally_normal_maps.api')
MAX_BODY_BYTES = 128 * 1024
MAX_RESPONSE_BYTES = 16 * 1024 * 1024
Level = Literal['country', 'province', 'region', 'municipality', 'city_area', 'electoral_district']
Layer = Literal['administrative', 'federal', 'provincial', 'municipal']
REFERENCE_RESPONSES = {
    304: {'description': 'Authenticated representation unchanged; dataset precondition passed'},
    401: {'description': 'Valid bearer token required'},
    404: {'description': 'Unknown area or evidence record'},
    412: {'description': 'Dataset version or continuation is stale'},
    422: {'description': 'Unsupported selection or invalid continuation'},
    429: {'description': 'Request limit reached'},
    503: {'description': 'Dataset or bounded reference representation unavailable'},
}


def etag_matches(header, etag):
    """GET If-None-Match uses weak comparison and supports lists and wildcard."""
    if header is None:
        return False
    header = header.strip()
    if header == '*':
        return True
    token = r'(?:W/)?"[\x21\x23-\x7e\x80-\xff]*"'
    if not re.fullmatch(r'\s*' + token + r'\s*(?:,\s*' + token + r'\s*)*', header):
        return False
    return any(value.removeprefix('W/') == etag for value in re.findall(token, header))


@dataclass(frozen=True)
class Settings:
    dataset: Path
    manifest_sha256: str | None = None
    mode: str = 'local'
    tokens: dict[str, str] = field(default_factory=dict, repr=False)
    allowed_hosts: tuple[str, ...] = ('localhost', '127.0.0.1', '::1')
    cors_origins: tuple[str, ...] = ()
    requests_per_minute: int = 120
    bundle: Path | None = None
    cover_catalogue: Path | None = None
    cover_catalogue_sha256: str | None = None
    area_links: Path | None = None
    area_links_sha256: str | None = None
    outdoor_release: Path | None = None
    outdoor_sha256: str | None = None

    def __post_init__(self):
        if self.mode not in {'local', 'production'}:
            raise CatalogueError('MAPS_MODE must be local or production.')
        if (not isinstance(self.tokens, dict) or len(self.tokens) > 100
                or any(not isinstance(k, str) or not 1 <= len(k) <= 64
                       or not isinstance(v, str) or re.fullmatch(r'[A-Za-z0-9._~-]{32,256}', v) is None for k, v in self.tokens.items())
                or len(set(self.tokens.values())) != len(self.tokens)):
            raise CatalogueError('API tokens must be unique 32–256-character secrets mapped to client names.')
        if not self.allowed_hosts or '*' in self.allowed_hosts:
            raise CatalogueError('Configure explicit API hostnames, without an unrestricted wildcard.')
        if any(not s.startswith(('https://', 'http://localhost:', 'http://127.0.0.1:')) for s in self.cors_origins):
            raise CatalogueError('CORS origins must use HTTPS or explicit local development origins.')
        if not 1 <= self.requests_per_minute <= 100_000:
            raise CatalogueError('Request limit must be 1–100,000 per minute per client and process.')
        if self.mode == 'production' and (not self.manifest_sha256 or not self.tokens):
            raise CatalogueError('Production requires a pinned manifest and API tokens.')

    @classmethod
    def from_env(cls):
        bundle = Path(os.environ['MAPS_BUNDLE']) if os.environ.get('MAPS_BUNDLE') else None
        path = os.environ.get('MAPS_DATASET')
        digest = os.environ.get('MAPS_MANIFEST_SHA256') or None
        if bundle:
            from .deployment import read_deployment
            record = read_deployment(bundle)
            if (path and Path(path).resolve() != (bundle / 'dataset').resolve()
                    or digest and digest != record['dataset_manifest_sha256']
                    or os.environ.get('MAPS_DATASET_S3_URI')):
                raise CatalogueError('A combined deployment cannot override its bundled dataset.')
            path, digest = str(bundle / 'dataset'), record['dataset_manifest_sha256']
        if not path:
            raise CatalogueError('Set MAPS_DATASET to an exported serving release.')
        if os.environ.get('MAPS_ALLOW_ANONYMOUS') == 'true':
            raise CatalogueError('Anonymous API hosting is no longer supported. Remove MAPS_ALLOW_ANONYMOUS and configure MAPS_API_TOKENS.')
        try:
            tokens = json.loads(os.environ.get('MAPS_API_TOKENS', '{}'))
            rate = int(os.environ.get('MAPS_REQUESTS_PER_MINUTE', '120'))
        except (ValueError, TypeError):
            raise CatalogueError('Invalid API token or request-limit configuration.') from None
        return cls(dataset=Path(path), manifest_sha256=digest, bundle=bundle,
                   mode=os.environ.get('MAPS_MODE', 'local'), tokens=tokens,
                   allowed_hosts=tuple(s.strip() for s in os.environ.get('MAPS_ALLOWED_HOSTS', 'localhost,127.0.0.1,::1').split(',') if s.strip()),
                   cors_origins=tuple(s.strip() for s in os.environ.get('MAPS_CORS_ORIGINS', '').split(',') if s.strip()),
                   requests_per_minute=rate,
                   outdoor_release=os.environ.get('MAPS_OUTDOOR_RELEASE') or None,
                   outdoor_sha256=os.environ.get('MAPS_OUTDOOR_SHA256') or None,
                   **cover_settings('MAPS'))


class AccessMiddleware:
    """Bounded request input and per-process abuse limits, without access logging."""

    def __init__(self, app, settings):
        self.app, self.settings = app, settings
        self.host_checked = TrustedHostMiddleware(app, allowed_hosts=list(settings.allowed_hosts), www_redirect=False)
        self.buckets = OrderedDict()

    async def reject(self, scope, receive, send, status, message, headers=None):
        response = JSONResponse({'error': message}, status_code=status,
                                headers={'Cache-Control': 'no-store', **(headers or {})})
        await response(scope, receive, send)

    async def __call__(self, scope, receive, send):
        if scope['type'] != 'http':
            return await self.app(scope, receive, send)
        # Use the same mount-relative path as Starlette's router for access checks.
        path = get_route_path(scope)
        # Health checks reveal no location or credentials and support load-balancer IP Host headers.
        if path in {'/healthz', '/readyz'}:
            return await self.app(scope, receive, send)
        headers = {}
        for key, value in scope.get('headers', []):
            if key in headers and key in {b'authorization', b'content-length', b'host'}:
                return await self.reject(scope, receive, send, 400, 'Duplicate security-sensitive header.')
            headers[key] = value
        if len(scope.get('query_string', b'')) > 2048:
            return await self.reject(scope, receive, send, 414, 'Query string is too long.')
        if scope['method'] == 'OPTIONS':
            return await self.host_checked(scope, receive, send)
        if path.startswith('/v1/'):
            identity = None
            authorization = headers.get(b'authorization', b'')
            if authorization[:7].lower() == b'bearer ' and len(authorization) <= 263:
                candidate = authorization[7:]
                for name, token in self.settings.tokens.items():
                    if secrets.compare_digest(candidate, token.encode()):
                        identity = name
            if identity is None:
                host = (scope.get('client') or ('',))[0]
                try:
                    loopback = ipaddress.ip_address(host).is_loopback
                except ValueError:
                    loopback = False
                local = self.settings.mode == 'local' and not self.settings.tokens and loopback
                if authorization or not local:
                    return await self.reject(scope, receive, send, 401, 'A valid bearer token is required.', {'WWW-Authenticate': 'Bearer'})
                identity = f'anonymous:{host}'
            now = time.monotonic()
            started, count = self.buckets.pop(identity, (now, 0))
            if now - started >= 60:
                started, count = now, 0
            self.buckets[identity] = (started, count + 1)
            while len(self.buckets) > 1000:
                self.buckets.popitem(last=False)
            if count >= self.settings.requests_per_minute:
                return await self.reject(scope, receive, send, 429, 'Request limit reached.', {'Retry-After': str(max(1, int(60 - now + started)))})
        try:
            length = headers.get(b'content-length')
            if length is not None and (int(length) < 0 or int(length) > MAX_BODY_BYTES):
                return await self.reject(scope, receive, send, 413, 'Request body is too large.')
        except ValueError:
            return await self.reject(scope, receive, send, 400, 'Invalid Content-Length.')
        if headers.get(b'content-encoding', b'identity') != b'identity':
            return await self.reject(scope, receive, send, 415, 'Compressed request bodies are unsupported.')

        async def collect():
            body = bytearray()
            while True:
                message = await receive()
                if message['type'] == 'http.disconnect':
                    raise ConnectionError
                body.extend(message.get('body', b''))
                if len(body) > MAX_BODY_BYTES:
                    raise OverflowError
                if not message.get('more_body', False):
                    return bytes(body)
        try:
            body = await asyncio.wait_for(collect(), timeout=10)
        except OverflowError:
            return await self.reject(scope, receive, send, 413, 'Request body is too large.')
        except TimeoutError:
            return await self.reject(scope, receive, send, 408, 'Request body timed out.')
        except ConnectionError:
            return
        consumed = False

        async def bounded_receive():
            nonlocal consumed
            if not consumed:
                consumed = True
                return {'type': 'http.request', 'body': body, 'more_body': False}
            return await receive()

        async def secure_send(message):
            if message['type'] == 'http.response.start':
                out = list(message.get('headers', []))
                out.extend([(b'x-content-type-options', b'nosniff'), (b'referrer-policy', b'no-referrer')])
                if not any(k.lower() == b'cache-control' for k, _ in out):
                    out.append((b'cache-control', b'no-store'))
                dataset = getattr(scope.get('app').state, 'dataset', None)
                if dataset:
                    out.append((b'x-maps-dataset-version', dataset.version.encode()))
                if path.startswith('/v1/display-packages/') or path.startswith('/v1/areas/') and path.endswith('/display-package'):
                    LOG.debug('Display package route=%s status=%d dataset=%s',
                              'artifact' if path.startswith('/v1/display-packages/') else 'descriptor',
                              message['status'], dataset.version if dataset else 'unloaded')
                message = {**message, 'headers': out}
            await send(message)
        return await self.host_checked(scope, bounded_receive, secure_send)


class Area(BaseModel):
    model_config = ConfigDict(extra='allow')
    id: str
    source_id: str
    name: str
    kind: str
    level: Level
    parent_id: str | None
    country_id: str
    assignment_status: str
    geometry_available: bool
    display_available: bool
    child_count: int
    aliases: list[str]
    issues: list[str]


class CatalogueArea(Area):
    population: Population | None = None
    population_unavailable_reason: Unavailable | None = 'no_source'


class AreaPage(BaseModel):
    dataset_version: str
    total: int
    offset: int
    limit: int
    next_offset: int | None
    items: list[CatalogueArea]


class ElectoralMunicipalities(BaseModel):
    id: str
    catalogue_code: str
    name: str
    aliases: list[str]
    province_id: str
    layer: Literal['federal', 'provincial']
    edition: str
    edition_status: str
    authority: str
    effective_date: str | None
    valid_to: str | None
    assignment_status: str
    municipality_ids: list[str]


class ElectoralMunicipalityPage(BaseModel):
    dataset_version: str
    total: int
    offset: int
    limit: int
    next_offset: int | None
    items: list[ElectoralMunicipalities]


class AreaDetail(BaseModel):
    dataset_version: str
    area: CatalogueArea


class PointInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    longitude: Annotated[float, Field(strict=True, ge=-180, le=180, allow_inf_nan=False)]
    latitude: Annotated[float, Field(strict=True, ge=-90, le=90, allow_inf_nan=False)]


class LookupInput(PointInput):
    layers: Annotated[list[Layer], Field(min_length=1, max_length=4)] = ['administrative']
    editions: dict[Layer, Annotated[list[str], Field(min_length=1, max_length=30)]] = {}


class BatchInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    points: Annotated[list[LookupInput], Field(min_length=1, max_length=100)]


class Match(Area):
    match_basis: Literal['geometry', 'hierarchy']


class LookupResult(BaseModel):
    dataset_version: str
    qualification: Literal['review_required']
    status: Literal['matched', 'no_match', 'ambiguous', 'review_required']
    longitude: float
    latitude: float
    ambiguous: bool
    matches: list[Match]
    direct_match_ids: list[str]
    review_candidate_ids: list[str]
    unlocated_missing_geometry_ids: list[str]
    hierarchy_geometry_disagreements: list[dict[str, str]]
    layers: dict[str, 'LookupResult'] | None = None
    layer: Layer | None = None
    selected_editions: list[str] | None = None
    coverage: dict | None = None
    municipal_coverage: list[dict] | None = None


class BatchResult(BaseModel):
    dataset_version: str
    results: list[LookupResult]


def display_descriptor_response(request, body, etag):
    headers = {'ETag': etag, 'Cache-Control': 'private, no-store', 'Vary': 'Authorization'}
    if etag_matches(request.headers.get('If-None-Match'), etag):
        return Response(status_code=304, headers=headers)
    headers['Content-Length'] = str(len(body))
    return Response(b'' if request.method == 'HEAD' else body, media_type='application/json', headers=headers)


def display_artifact_response(request, packages, geometry_sha256):
    if 'range' in request.headers: raise PackageError(422, 'range_not_supported')
    encoding = negotiate_encoding(request.headers.get('Accept-Encoding'))
    path, spec = packages.artifact(geometry_sha256, encoding)
    etag = '"' + spec['sha256'] + '"'
    headers = {'ETag': etag, 'Cache-Control': 'private, no-store', 'Vary': 'Authorization, Accept-Encoding'}
    if encoding == 'gzip': headers['Content-Encoding'] = 'gzip'
    if etag_matches(request.headers.get('If-None-Match'), etag):
        return Response(status_code=304, headers=headers)
    headers.update({'Content-Length': str(spec['bytes']), 'Accept-Ranges': 'none'})
    # FileResponse handles HEAD without reading the body and supplies the same
    # file metadata headers (including Last-Modified) as GET.
    return FileResponse(path, media_type='application/geo+json', headers=headers)


def cover_settings(prefix):
    path = os.environ.get(f'{prefix}_COVER_CATALOGUE')
    links = os.environ.get(f'{prefix}_AREA_LINKS')
    return dict(area_links=Path(links) if links else None,
                area_links_sha256=os.environ.get(f'{prefix}_AREA_LINKS_SHA256') or None,
                cover_catalogue=Path(path) if path else None,
                cover_catalogue_sha256=os.environ.get(f'{prefix}_COVER_CATALOGUE_SHA256') or None)


async def prepare_covers(app, settings, areas, *, municipal_level: Literal["municipality", "place"]):
    app.state.area_links = None
    if settings.area_links or settings.area_links_sha256:
        try:
            if not settings.area_links or not settings.area_links_sha256:
                raise ValueError('Incomplete municipal reference configuration')
            active = {k for k, a in areas.items() if a['level'] == municipal_level
                      and a.get('lifecycle_status') != 'superseded'}
            app.state.area_links = await asyncio.to_thread(
                load_links, settings.area_links, settings.area_links_sha256, app.state.dataset.version, active)
        except (OSError, ValueError) as error:
            LOG.error('Municipal references unavailable (%s). Check the file, digest and dataset.',
                      type(error).__name__)
    app.state.covers = None
    if settings.cover_catalogue or settings.cover_catalogue_sha256:
        try:
            if not settings.cover_catalogue or not settings.cover_catalogue_sha256:
                raise ValueError('Incomplete cover configuration')
            app.state.covers = await asyncio.to_thread(
                load_catalogue, settings.cover_catalogue, settings.cover_catalogue_sha256,
                areas)
        except (OSError, ValueError) as error:
            # Isolate optional photography failures from geographic lookups.
            LOG.error('Cover catalogue unavailable (%s). Check the file, digest and area IDs.',
                      type(error).__name__)


def add_cover_routes(app, settings, dataset, *, dependencies=None):
    cover_responses = {
        **REFERENCE_RESPONSES,
        404: {'description': 'Optional cover catalogue is not configured'},
        422: {'description': 'Query parameters are unsupported'},
        503: {'description': 'Dataset or configured cover catalogue unavailable'},
    }

    @app.head('/v1/area-links', response_model=LinkPage, tags=['Areas'],
              dependencies=dependencies, responses=REFERENCE_RESPONSES)
    @app.get('/v1/area-links', response_model=LinkPage, tags=['Areas'],
             dependencies=dependencies, responses=REFERENCE_RESPONSES)
    def area_links(request: Request, offset: int = Query(0, ge=0), data=Depends(dataset)):
        """Suggested municipal links. Use offsets 0, 200, … with the same revision."""
        if set(request.query_params) - {'offset'} or len(request.query_params.getlist('offset')) > 1:
            raise HTTPException(422, 'Unexpected query parameters.')
        if not settings.area_links and not settings.area_links_sha256:
            raise HTTPException(404, 'Municipal references not configured.')
        if request.app.state.area_links is None:
            raise HTTPException(503, 'Municipal references unavailable.')
        page = request.app.state.area_links.get(offset)
        if not page:
            raise HTTPException(422, 'Invalid municipal reference offset.')
        return display_descriptor_response(request, *page)

    @app.head('/v1/cover-candidates', response_model=CoverCatalogue, tags=['Areas'],
              dependencies=dependencies, responses=cover_responses)
    @app.get('/v1/cover-candidates', response_model=CoverCatalogue, tags=['Areas'],
              dependencies=dependencies, responses=cover_responses)
    def cover_candidates(request: Request, data=Depends(dataset)):
        """Independent Commons metadata for editorial review. Contains no approved images."""
        if request.query_params:
            raise HTTPException(422, 'Unsupported cover catalogue query parameter.')
        if not settings.cover_catalogue and not settings.cover_catalogue_sha256:
            raise HTTPException(404, 'Cover catalogue not configured.')
        if request.app.state.covers is None:
            raise HTTPException(503, 'Cover catalogue unavailable.')
        return display_descriptor_response(request, *request.app.state.covers)


def create_app(settings=None):
    settings = settings or Settings.from_env()

    @asynccontextmanager
    async def lifespan(app):
        if settings.bundle:
            from .deployment import verify_deployment
            data, deployment, site = await asyncio.to_thread(verify_deployment, settings.bundle)
            if (data.version != settings.manifest_sha256
                    or settings.dataset.resolve() != (settings.bundle / 'dataset').resolve()):
                raise CatalogueError('Serving settings differ from the combined deployment.')
            app.state.dataset, app.state.deployment, app.state.site = data, deployment, site
        else:
            app.state.dataset = await asyncio.to_thread(Dataset, settings.dataset, settings.manifest_sha256)
        await prepare_covers(app, settings, app.state.dataset.areas, municipal_level="municipality")
        await asyncio.to_thread(outdoor_display.prepare, app, settings)
        app.state.references = None
        try:
            app.state.references = await asyncio.to_thread(ReferenceIndex, app.state.dataset)
        except Exception:
            # A reference-index failure must not disable the established lookup
            # API or masquerade as successful, empty evidence.
            LOG.exception('Reference evidence index could not be prepared')
        app.state.circles = None
        try:
            app.state.circles = await asyncio.to_thread(CircleIndex, app.state.dataset)
        except Exception:
            LOG.exception('Municipal circle index could not be prepared')
        LOG.info('Serving geography release %s (%d areas)', app.state.dataset.version, len(app.state.dataset.areas))
        yield
        del app.state.dataset
        del app.state.area_links
        del app.state.covers
        del app.state.references
        del app.state.circles

    app = FastAPI(title='Totally Normal Maps', version='1.0.0', lifespan=lifespan,
                  description='Read-only reference geography. API v1; independently versioned, review-required datasets. Coordinates use WGS84 longitude/latitude. Public source code does not grant access to a hosted service.',
                  redoc_url=None)
    app.add_middleware(CORSMiddleware, allow_origins=list(settings.cors_origins),
                       allow_methods=['GET', 'HEAD', 'POST'], allow_headers=['Authorization', 'Content-Type', 'If-Match', 'If-None-Match', 'If-Circle-Revision'],
                       expose_headers=['X-Maps-Dataset-Version', 'ETag'], allow_credentials=False)
    app.add_middleware(AccessMiddleware, settings=settings)
    outdoor_display.register(app, etag_matches)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request, exc):
        return JSONResponse({'error': 'Invalid request.', 'details': [
            {k: issue[k] for k in ('loc', 'msg', 'type')} for issue in exc.errors()]}, status_code=422)

    @app.exception_handler(PackageError)
    async def package_error(request, exc):
        if exc.status == 503:
            LOG.error('Display package delivery failed for dataset %s',
                      getattr(getattr(request.app.state, 'dataset', None), 'version', 'unloaded'),
                      exc_info=(type(exc), exc, exc.__traceback__))
        return JSONResponse({'error': exc.code, 'code': exc.code}, status_code=exc.status,
                            headers={'Cache-Control': 'private, no-store'})

    @app.exception_handler(CatalogueError)
    async def geography_selection_error(request, exc):
        return JSONResponse({'error': str(exc)}, status_code=422)

    @app.exception_handler(ReferenceError)
    async def reference_error(request, exc):
        return JSONResponse({'error': exc.message}, status_code=exc.status, headers={'Cache-Control': 'no-store'})

    @app.exception_handler(Exception)
    async def unexpected_error(request, exc):
        LOG.error('Unhandled API failure', exc_info=(type(exc), exc, exc.__traceback__))
        return JSONResponse({'error': 'Internal service error.'}, status_code=500, headers={'Cache-Control': 'no-store'})

    def dataset(request: Request):
        data = getattr(request.app.state, 'dataset', None)
        if data is None:
            raise HTTPException(503, 'Dataset not loaded.')
        expected = request.headers.get('If-Match')
        if expected is not None and expected != f'"{data.version}"':
            raise HTTPException(412, 'Dataset version differs from If-Match; use the quoted dataset_version.')
        return data

    def references(request, allowed):
        dataset(request)  # Version preconditions always precede cache shortcuts.
        if set(request.query_params) - set(allowed):
            raise HTTPException(422, 'Unsupported reference query parameter.')
        for key in allowed:
            if key != 'edition' and len(request.query_params.getlist(key)) > 1:
                raise HTTPException(422, 'Repeated reference query parameter.')
        index = getattr(request.app.state, 'references', None)
        if index is None:
            raise HTTPException(503, 'Reference evidence is unavailable.')
        return index

    def reference_response(result, request):
        body, etag = result
        headers = {'ETag': etag, 'Cache-Control': 'private, no-cache', 'Vary': 'Authorization'}
        if etag_matches(request.headers.get('If-None-Match'), etag):
            return Response(status_code=304, headers=headers)
        return Response(body, media_type='application/json', headers=headers)

    def area(data, uid):
        if uid not in data.areas:
            raise HTTPException(404, 'Unknown geographic area.')
        return data.areas[uid]

    def geo_response(payload, request):
        body = json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(',', ':')).encode()
        if len(body) > MAX_RESPONSE_BYTES:
            raise HTTPException(413, 'Boundary response exceeds 16 MiB; use display resolution or a smaller page.')
        etag = '"' + hashlib.sha256(body).hexdigest() + '"'
        if request.headers.get('If-None-Match') == etag:
            return Response(status_code=304, headers={'ETag': etag})
        return Response(body, media_type='application/geo+json', headers={'ETag': etag})

    @app.get('/healthz', tags=['Health'])
    def health():
        return {'status': 'ok'}

    @app.get('/readyz', tags=['Health'])
    def ready(request: Request):
        # Health checks bypass the middleware's default cache policy. Readiness
        # and deployment fingerprints must describe the instance being queried.
        headers = {'Cache-Control': 'no-store'}
        if not getattr(request.app.state, 'dataset', None):
            raise HTTPException(503, 'Dataset not loaded.', headers=headers)
        deployment = getattr(request.app.state, 'deployment', None)
        return JSONResponse({'status': 'ready', **({k: deployment[k] for k in (
            'deployment_version', 'dataset_manifest_sha256', 'website_manifest_sha256', 'code_sha256')} if deployment else {})},
            headers=headers)

    @app.get('/', include_in_schema=False)
    def website_home(request: Request):
        deployment = getattr(request.app.state, 'deployment', None)
        if deployment is None:
            raise HTTPException(404, 'No public website is bundled with this API.')
        offline = '?background=none' if request.query_params.get('background') == 'none' else ''
        return RedirectResponse('/maps/' + deployment['website_manifest_sha256'] + '/index.html' + offline, status_code=307,
                                headers={'Cache-Control': 'no-store'})

    @app.api_route('/maps/{version}/{name:path}', methods=['GET', 'HEAD'], include_in_schema=False)
    def website_asset(version: str, name: str, request: Request):
        deployment = getattr(request.app.state, 'deployment', None)
        if deployment is None or version != deployment['website_manifest_sha256']:
            raise HTTPException(404, 'This website version is not served by this deployment.')
        files = request.app.state.site['files']
        if name not in files:
            raise HTTPException(404, 'Unknown public map asset.')
        root = settings.bundle / 'site'
        path = root / name
        if any(p.is_symlink() for p in (root, path, path.parent)) or not path.is_file():
            raise HTTPException(404, 'Public map asset unavailable.')
        headers = {'ETag': '"' + files[name]['sha256'] + '"',
                   'Cache-Control': 'public, max-age=31536000, immutable',
                   'Content-Security-Policy': MAP_CSP}
        if request.headers.get('If-None-Match') == headers['ETag']:
            return Response(status_code=304, headers=headers)
        media = 'application/geo+json' if name.endswith('.geojson') else None
        return FileResponse(path, media_type=media, headers=headers)

    @app.get('/v1/datasets/current', tags=['Dataset'])
    def current(request: Request):
        return dataset(request).summary

    @app.get('/v1/datasets/current/summary', response_model=Summary, tags=['Dataset'],
             responses=REFERENCE_RESPONSES, summary='Compact selected dataset summary (maximum 16 KiB)')
    def reference_summary(request: Request, layer: Layer = 'administrative',
                          edition: list[str] | None = Query(None, max_length=30)):
        index = references(request, {'layer', 'edition'})
        return reference_response(index.summary(layer, edition), request)

    @app.get('/v1/datasets/current/coverage', response_model=Page[CoverageItem], tags=['Dataset'],
             responses=REFERENCE_RESPONSES, summary='Scoped coverage evidence references (maximum 128 KiB)')
    def reference_coverage(request: Request, area_id: str = Query(..., min_length=1, max_length=100),
            layer: Layer = 'administrative', include_descendants: bool = False,
            edition: list[str] | None = Query(None, max_length=30), limit: int = Query(50, ge=1, le=100),
            cursor: str | None = Query(None, min_length=1, max_length=512)):
        index = references(request, {'layer', 'area_id', 'include_descendants', 'edition', 'limit', 'cursor'})
        return reference_response(index.records('coverage', layer=layer, area_id=area_id,
            descendants=include_descendants, editions=edition, limit=limit, cursor=cursor), request)

    @app.get('/v1/datasets/current/sources', response_model=Page[SourceItem], tags=['Dataset'],
             responses=REFERENCE_RESPONSES, summary='Scoped, deduplicated source credits (maximum 128 KiB)')
    def reference_sources(request: Request, area_id: str = Query(..., min_length=1, max_length=100),
            layer: Layer = 'administrative', include_descendants: bool = False,
            edition: list[str] | None = Query(None, max_length=30), limit: int = Query(50, ge=1, le=100),
            cursor: str | None = Query(None, min_length=1, max_length=512)):
        index = references(request, {'layer', 'area_id', 'include_descendants', 'edition', 'limit', 'cursor'})
        return reference_response(index.records('sources', layer=layer, area_id=area_id,
            descendants=include_descendants, editions=edition, limit=limit, cursor=cursor), request)

    @app.get('/v1/datasets/current/editions', response_model=Page[EditionItem], tags=['Dataset'],
             responses=REFERENCE_RESPONSES, summary='Discover retained boundary editions without the full layer report')
    def reference_editions(request: Request, layer: Layer = 'administrative',
            area_id: str = Query('ca', min_length=1, max_length=100), include_descendants: bool = True,
            limit: int = Query(50, ge=1, le=100), cursor: str | None = Query(None, min_length=1, max_length=512)):
        index = references(request, {'layer', 'area_id', 'include_descendants', 'limit', 'cursor'})
        return reference_response(index.records('editions', layer=layer, area_id=area_id,
            descendants=include_descendants, limit=limit, cursor=cursor), request)

    @app.get('/v1/datasets/current/evidence/{evidence_id}', response_model=Page[EvidenceItem], tags=['Dataset'],
             responses=REFERENCE_RESPONSES, summary='One paginated evidence node; nested values are linked, never expanded')
    def reference_evidence(evidence_id: str, request: Request, limit: int = Query(50, ge=1, le=100),
            cursor: str | None = Query(None, min_length=1, max_length=512)):
        index = references(request, {'limit', 'cursor'})
        return reference_response(index.evidence(evidence_id, limit, cursor), request)

    add_cover_routes(app, settings, dataset)

    @app.get('/v1/countries', response_model=AreaPage, tags=['Areas'])
    def countries(request: Request):
        data = dataset(request)
        return population_page(data, data.page(level='country'))

    @app.get('/v1/layers', tags=['Areas'])
    def geography_layers(request: Request):
        data = dataset(request)
        return {'dataset_version': data.version, 'items': data.summary['layers']}

    @app.get('/v1/municipal-coverage', tags=['Areas'])
    def municipal_coverage(request: Request, province: str | None = Query(None, pattern=r'^\d{2}$'),
                           status: str | None = Query(None, max_length=30),
                           offset: int = Query(0, ge=0, le=100_000), limit: int = Query(100, ge=1, le=500)):
        from .catalogue import PROVINCES
        from .municipal_elections import COVERAGE
        if province is not None and province not in PROVINCES: raise HTTPException(422,'Unknown province.')
        if status is not None and status not in COVERAGE: raise HTTPException(422,'Unknown coverage status.')
        data = dataset(request)
        rows = [r for r in data.municipal_coverage.values() if (province is None or r['province']==province)
                and (status is None or r['status']==status)]
        return {'dataset_version':data.version,'total':len(rows),'offset':offset,'limit':limit,
                'next_offset':offset+limit if offset+limit<len(rows) else None,'items':rows[offset:offset+limit]}

    @app.get('/v1/electoral/municipalities', response_model=ElectoralMunicipalityPage, tags=['Areas'],
             responses={412: {'description': 'The dataset version changed.'},
                        428: {'description': 'Continuation pages require a dataset If-Match precondition.'}})
    def electoral_municipalities(request: Request, layer: Literal['federal', 'provincial'],
                                 province_id: str = Query(..., pattern=r'^ca-[a-z]{2}$'),
                                 offset: int = Query(0, ge=0, le=10000),
                                 limit: int = Query(12, ge=1, le=12),
                                 if_match: str | None = Header(None, alias='If-Match',
                                     description='Quoted dataset_version, required when offset > 0.')):
        """Default electoral editions with same-province municipal overlaps."""
        if len(request.headers.getlist('If-Match')) > 1:
            raise HTTPException(400, 'Only one dataset version can be selected.')
        data = dataset(request)
        if offset and if_match is None:
            raise HTTPException(428, 'Continuation requires the quoted dataset_version in If-Match.')
        if data.areas.get(province_id, {}).get('level') != 'province':
            raise HTTPException(404, 'Unknown province or territory')
        return data.electoral_municipalities(layer, province_id, offset, limit)

    @app.get('/v1/areas', response_model=AreaPage, tags=['Areas'])
    def areas(request: Request, parent_id: str | None = Query(None, max_length=100),
              level: Level | None = None, q: str | None = Query(None, min_length=1, max_length=120),
              search_mode: Literal['catalogue', 'ranked'] = 'catalogue',
              offset: int = Query(0, ge=0, le=100_000), limit: int = Query(100, ge=1, le=500),
              include_historical: bool = False, layer: Layer = 'administrative',
              edition: list[str] | None = Query(None, max_length=30),
              within_id: str | None = Query(None, max_length=100)):
        data = dataset(request)
        if parent_id is not None:
            area(data, parent_id)
        if within_id is not None: area(data, within_id)
        return population_page(data, data.page(parent_id=parent_id, level=level, query=q, offset=offset,
            limit=limit, include_historical=include_historical, layer=layer, editions=edition,
            within_id=within_id, search_mode=search_mode))

    @app.get('/v1/areas/boundaries', tags=['Boundaries'])
    def area_boundaries(request: Request, layer: Layer = 'administrative',
                        level: Level | None = None, within_id: str | None = Query(None, max_length=100),
                        edition: list[str] | None = Query(None, max_length=30),
                        offset: int = Query(0, ge=0, le=100_000), limit: int = Query(100, ge=1, le=500),
                        representation: Literal['legacy', 'compact'] = 'legacy'):
        data = dataset(request)
        if within_id is not None: area(data, within_id)
        page = data.page(layer=layer, editions=edition, within_id=within_id,
                         level=level or ('electoral_district' if layer != 'administrative' else None),
                         offset=offset, limit=limit)
        index = references(request, {'layer', 'level', 'within_id', 'edition', 'offset', 'limit', 'representation'}) if representation == 'compact' else None
        features = [data.boundary(r['id']) for r in page['items'] if r['display_available']]
        return geo_response({'type': 'FeatureCollection',
            'features': [index.compact_boundary(f) for f in features] if index else features,
            'dataset_version': data.version, 'total': page['total'], 'offset': offset, 'limit': limit,
            'next_offset': page['next_offset'],
            'unavailable_ids': [r['id'] for r in page['items'] if not r['display_available']]}, request)

    package_responses = {**REFERENCE_RESPONSES,
        409: {'description': 'package_not_built or scope_too_large; no HTTP-triggered build'},
        406: {'description': 'Neither gzip nor identity encoding is acceptable'}}

    def package_data(request, allowed):
        data = dataset(request)
        if set(request.query_params) - set(allowed) or any(len(request.query_params.getlist(k)) != 1 for k in request.query_params):
            raise PackageError(422, 'unsupported_parameter')
        return data

    group_responses = {**REFERENCE_RESPONSES,
        409: {'model': GroupPageError, 'description': 'package_not_built; no published package index'},
        413: {'model': GroupPageError, 'description': 'group_page_too_large; one complete item cannot fit the page byte budget'},
        428: {'description': 'Continuation requires the quoted dataset_version in If-Match'}}

    @app.head('/v1/display-groups/', response_model=DisplayGroupPage,
              tags=['Display packages'], responses=group_responses)
    @app.get('/v1/display-groups/', response_model=DisplayGroupPage,
             tags=['Display packages'], responses=group_responses)
    def display_groups(request: Request, offset: int = Query(default=0, ge=0, le=10000),
                       limit: int = Query(default=25, ge=1, le=25)):
        from .display_groups import page
        data = package_data(request, {'offset', 'limit'})
        if offset and request.headers.get('If-Match') is None:
            raise HTTPException(428, 'Continuation requires the quoted dataset_version in If-Match.')
        body, etag = page(data, offset=offset, limit=limit)
        headers = {'ETag': etag, 'Cache-Control': 'private, no-store', 'Vary': 'Authorization'}
        if etag_matches(request.headers.get('If-None-Match'), etag):
            return Response(status_code=304, headers=headers)
        headers['Content-Length'] = str(len(body))
        return Response(b'' if request.method == 'HEAD' else body, media_type='application/json', headers=headers)

    @app.head('/v1/areas/{area_id}/display-package', response_model=DisplayDescriptor,
              tags=['Display packages'], responses=package_responses)
    @app.get('/v1/areas/{area_id}/display-package',
                   response_model=DisplayDescriptor, tags=['Display packages'], responses=package_responses)
    def display_package(area_id: str, request: Request, layer: Literal['administrative'] = 'administrative'):
        data = package_data(request, {'layer'})
        body, etag = data.packages.descriptor(area_id)
        return display_descriptor_response(request, body, etag)

    artifact_responses = {**package_responses, 200: {'content': {'application/geo+json': {}}}}

    @app.head('/v1/display-packages/{geometry_sha256}.geojson', response_class=FileResponse,
              tags=['Display packages'], responses=artifact_responses)
    @app.get('/v1/display-packages/{geometry_sha256}.geojson',
                   response_class=FileResponse, tags=['Display packages'], responses=artifact_responses)
    def display_artifact(geometry_sha256: str, request: Request):
        data = package_data(request, set())
        return display_artifact_response(request, data.packages, geometry_sha256)

    @app.get('/v1/areas/{area_id}', response_model=AreaDetail, tags=['Areas'])
    def detail(area_id: str, request: Request):
        data = dataset(request)
        return {'dataset_version': data.version, 'area': population_metadata(data, area(data, area_id))}

    @app.get('/v1/areas/{area_id}/children', response_model=AreaPage, tags=['Areas'])
    def children(area_id: str, request: Request, offset: int = Query(0, ge=0, le=100_000), limit: int = Query(100, ge=1, le=500),
                 layer: Layer = 'administrative', edition: list[str] | None = Query(None, max_length=30)):
        data = dataset(request)
        area(data, area_id)
        return population_page(data, data.page(parent_id=area_id, offset=offset, limit=limit, layer=layer, editions=edition))

    @app.get('/v1/areas/{area_id}/ancestors', tags=['Areas'])
    def ancestors(area_id: str, request: Request):
        data = dataset(request)
        area(data, area_id)
        return {'dataset_version': data.version, 'items': [population_metadata(data, row) for row in data.ancestors(area_id)]}

    @app.get('/v1/areas/{area_id}/boundary', tags=['Boundaries'], responses={200: {'content': {'application/geo+json': {}}}, 409: {'description': 'Boundary unavailable'}})
    def boundary(area_id: str, request: Request, resolution: Literal['display', 'full'] = 'display',
                 representation: Literal['legacy', 'compact'] = 'legacy'):
        data = dataset(request)
        area(data, area_id)
        try:
            payload = data.boundary(area_id, resolution)
        except CatalogueError as exc:
            raise HTTPException(409, str(exc)) from None
        if representation == 'compact':
            payload = references(request, {'resolution', 'representation'}).compact_boundary(payload)
        return geo_response(payload, request)

    @app.get('/v1/areas/{area_id}/children/boundaries', tags=['Boundaries'], responses={200: {'content': {'application/geo+json': {}}}})
    def children_boundaries(area_id: str, request: Request, offset: int = Query(0, ge=0, le=100_000), limit: int = Query(100, ge=1, le=500),
                 layer: Layer = 'administrative', edition: list[str] | None = Query(None, max_length=30),
                 representation: Literal['legacy', 'compact'] = 'legacy'):
        data = dataset(request)
        area(data, area_id)
        page = data.page(parent_id=area_id, offset=offset, limit=limit, layer=layer, editions=edition)
        features = [data.boundary(r['id']) for r in page['items'] if r['display_available']]
        if representation == 'compact':
            index = references(request, {'layer', 'edition', 'offset', 'limit', 'representation'})
            features = [index.compact_boundary(f) for f in features]
        return geo_response({'type': 'FeatureCollection', 'features': features,
            'dataset_version': data.version, 'total': page['total'], 'offset': offset, 'limit': limit,
            'next_offset': page['next_offset'], 'unavailable_ids': [r['id'] for r in page['items'] if not r['display_available']]}, request)

    @app.get('/v1/lookup', response_model=LookupResult, response_model_exclude_unset=True, tags=['Lookup'])
    def lookup(request: Request, longitude: float = Query(..., ge=-180, le=180, allow_inf_nan=False),
               latitude: float = Query(..., ge=-90, le=90, allow_inf_nan=False),
               layer: list[Layer] | None = Query(None, max_length=4),
               edition: list[str] | None = Query(None, max_length=30)):
        data = dataset(request)
        editions = {}
        for uid in edition or []:
            if uid not in data.editions: raise HTTPException(422, 'Unknown electoral edition.')
            editions.setdefault(data.editions[uid]['layer'], []).append(uid)
        return data.lookup(longitude, latitude, layers=layer, editions=editions)

    @app.post('/v1/lookup', response_model=LookupResult, response_model_exclude_unset=True, tags=['Lookup'])
    def lookup_post(point: LookupInput, request: Request):
        return dataset(request).lookup(point.longitude, point.latitude, layers=point.layers, editions=point.editions)

    @app.post('/v1/lookup/batch', response_model=BatchResult, response_model_exclude_unset=True, tags=['Lookup'])
    def batch(points: BatchInput, request: Request):
        data = dataset(request)
        return {'dataset_version': data.version, 'results': [data.lookup(p.longitude, p.latitude, layers=p.layers, editions=p.editions) for p in points.points]}

    @app.post('/v1/lookup/circle', response_model=CircleResult | CircleIDsResult, tags=['Lookup'],
              summary='All active catalogue municipalities intersecting a WGS84 circle (maximum 128 KiB)',
              responses={401: {'description': 'Valid bearer token required'},
                         409: {'description': 'Municipal coverage cannot be established for this circle', 'model': CircleIncomplete},
                         412: {'description': 'Dataset or circle revision precondition differs'},
                         413: {'description': 'Request body exceeds its byte limit'},
                         428: {'description': 'Continuation pages require a dataset If-Match precondition'},
                         429: {'description': 'Request limit reached; respect Retry-After'},
                         503: {'description': 'Circle index, computation budget or concurrency slot unavailable'}})
    def circle_lookup(point: CircleInput | CircleIDsInput, request: Request):
        if any(len(request.headers.getlist(k)) > 1 for k in ('If-Match', 'If-Circle-Revision')):
            raise HTTPException(422, 'Repeated circle precondition header.')
        data = dataset(request)
        if request.query_params:
            raise HTTPException(422, 'Circle inputs belong in the JSON body.')
        if point.offset and request.headers.get('If-Match') is None:
            raise HTTPException(428, 'Circle continuation requires the quoted dataset_version in If-Match.')
        revision = request.headers.get('If-Circle-Revision')
        if revision is not None and revision != str(CIRCLE_REVISION):
            raise HTTPException(412, 'Circle calculation revision differs.')
        index = getattr(request.app.state, 'circles', None)
        if index is None:
            raise HTTPException(503, 'Municipal circle discovery is unavailable.', headers={'Retry-After': '5'})
        try:
            result = index.lookup(point)
        except CircleUnavailable as exc:
            return JSONResponse({'error': exc.code, 'dataset_version': data.version,
                                 'representation_revision': CIRCLE_REVISION}, status_code=503,
                                headers={'Cache-Control': 'no-store', 'Retry-After': '5'})
        body = result.model_dump_json().encode('utf-8')
        if len(body) > CIRCLE_RESPONSE_BYTES:
            raise HTTPException(503, 'Circle response exceeds its byte budget.', headers={'Retry-After': '5'})
        return Response(body, media_type='application/json',
                        status_code=409 if isinstance(result, CircleIncomplete) else 200,
                        headers={'Cache-Control': 'no-store'})

    original_openapi = app.openapi

    def openapi():
        spec = original_openapi()
        spec.setdefault('components', {}).setdefault('securitySchemes', {})['BearerAuth'] = {'type': 'http', 'scheme': 'bearer'}
        for path, methods in spec['paths'].items():
            if path.startswith('/v1/'):
                for method in methods.values():
                    method['security'] = [{'BearerAuth': []}]
                    if (path.startswith('/v1/datasets/current/') or 'display-package' in path
                            or path in {'/v1/display-groups/', '/v1/cover-candidates', '/v1/area-links'}):
                        parameters = method.setdefault('parameters', [])
                        for name, description in (
                            ('If-Match', 'Quoted dataset_version precondition, not the representation ETag. Mismatch returns 412 before cache validation.'),
                            ('If-None-Match', 'Representation ETag(s); authenticated GET supports weak comparison and 304.')):
                            if not any(p['name'] == name and p['in'] == 'header' for p in parameters):
                                parameters.append({'name': name, 'in': 'header', 'required': False,
                                                   'schema': {'type': 'string'}, 'description': description})
                    if path == '/v1/lookup/circle':
                        parameters = method.setdefault('parameters', [])
                        for name, description in (
                            ('If-Match', 'Quoted dataset_version; required when offset > 0. Mismatch returns 412.'),
                            ('If-Circle-Revision', 'Optional circle calculation revision precondition, currently 2. Mismatch returns 412.')):
                            if not any(p['name'] == name and p['in'] == 'header' for p in parameters):
                                parameters.append({'name': name, 'in': 'header', 'required': False,
                                    'schema': {'type': 'string'}, 'description': description})
        return spec
    app.openapi = openapi
    return app
