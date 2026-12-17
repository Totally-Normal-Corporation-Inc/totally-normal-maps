"""Independent, version-bound municipal references. No network access."""
from collections import defaultdict
import hashlib
import re
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .cover_candidates import atomic_write
from .cover_catalogue import AREA_PATTERN, ITEM_PATTERN

PAGE_SIZE = 200
MAX_BYTES = 16 * 1024 * 1024
MAX_PAGE = 512 * 1024


def valid_website(value):
    """An outbound link for human review only. Never authorises a server fetch."""
    if (not isinstance(value, str) or len(value) > 1024 or not value.isprintable()
            or any(c.isspace() or c in '\\<>"' for c in value)):
        return False
    try:
        url = urlsplit(value)
        host = (url.hostname or '').encode('idna').decode('ascii').lower()
    except (ValueError, UnicodeError):
        return False
    # No userinfo, ports, encoded hosts, IP literals, local or numeric TLDs.
    return bool(url.scheme in ('http', 'https') and url.netloc.lower() == host
                and len(host) <= 253 and not host.endswith(('.local', '.internal', '.localhost', '.lan', '.home', '.invalid', '.test'))
                and re.fullmatch(r'(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}', host))


def valid_category(value):
    return (isinstance(value, str) and 0 < len(value) <= 240 and value.strip() == value
            and value.isprintable() and not any(c in value for c in '#<>[]|{}'))


class AreaLinks(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    area_id: str = Field(pattern=AREA_PATTERN)
    wikidata: str = Field(pattern=ITEM_PATTERN, max_length=32)
    websites: list[str] = Field(max_length=12)
    commons_categories: list[str] = Field(max_length=12)
    osm_relations: list[str] = Field(max_length=12)

    @model_validator(mode='after')
    def validate_fields(self):
        if (not all(valid_website(v) for v in self.websites)
                or not all(valid_category(v) for v in self.commons_categories)
                or not all(re.fullmatch(r'[1-9][0-9]{0,17}', v) for v in self.osm_relations)):
            raise ValueError('Invalid municipal reference')
        return self


class LinkCatalogue(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    dataset_version: str = Field(min_length=1, max_length=64)
    items: list[AreaLinks] = Field(min_length=1, max_length=100000)


class LinkPage(LinkCatalogue):
    revision: str = Field(pattern=r'^[a-f0-9]{64}$')
    offset: int
    total: int


def pages(body, digest, version, areas):
    if len(body) > MAX_BYTES or hashlib.sha256(body).hexdigest() != digest:
        raise ValueError('Oversized link catalogue or incorrect digest')
    catalogue = LinkCatalogue.model_validate_json(body)
    rows = catalogue.items
    if (catalogue.dataset_version != version or catalogue.model_dump_json().encode() != body
            or [r.area_id for r in rows] != sorted({r.area_id for r in rows})
            or len({r.wikidata for r in rows}) != len(rows)
            or any(r.area_id not in areas for r in rows)):
        raise ValueError('Invalid municipal identities or release')
    result = {}
    for offset in range(0, len(rows), PAGE_SIZE):
        page = LinkPage(dataset_version=version, items=rows[offset:offset + PAGE_SIZE],
                        offset=offset, total=len(rows), revision=digest).model_dump_json().encode()
        if len(page) > MAX_PAGE:
            raise ValueError('Oversized link page')
        result[offset] = (page, f'"{digest}-{offset}"')
    return result


def load_links(path, digest, version, areas):
    with path.open('rb') as stream:
        return pages(stream.read(MAX_BYTES + 1), digest, version, areas)


def export_links(path, records, result, version):
    """Only use the primary one-to-one identity accepted by inventory()."""
    values = defaultdict(lambda: defaultdict(set))
    for binding in result['results']['bindings']:
        if 'end' in binding or 'dissolved' in binding:
            continue
        key = binding['item']['value'].rsplit('/', 1)[-1]
        for name in ('site', 'category', 'relation'):
            if name in binding:
                values[key][name].add(binding[name]['value'])
    items = []
    sites_without_media = 0
    rejected = 0
    for record in records:
        if 'identity' not in record:
            continue
        item = record['identity']['item']
        fields = values[item]
        sites = sorted(filter(valid_website, fields['site']))
        if sites and not record['media']:
            sites_without_media += 1
        cats = sorted(filter(valid_category, fields['category']))
        relations = sorted(v for v in fields['relation'] if re.fullmatch(r'[1-9][0-9]{0,17}', v))
        rejected += sum(map(len, fields.values())) - len(sites) - len(cats) - len(relations)
        items.append(AreaLinks(area_id=record['id'], wikidata=item, websites=sites,
                               commons_categories=cats, osm_relations=relations))
    body = LinkCatalogue(dataset_version=version, items=items).model_dump_json().encode()
    digest = hashlib.sha256(body).hexdigest()
    pages(body, digest, version, {r['id'] for r in records})
    atomic_write(path, body)
    return dict(dataset_version=version, sha256=digest, matched=len(items), rejected_values=rejected,
                with_websites=sum(bool(r.websites) for r in items),
                with_websites_without_media=sites_without_media,
                with_http=sum(any(url.startswith('http:') for url in r.websites) for r in items),
                with_categories=sum(bool(r.commons_categories) for r in items),
                with_osm=sum(bool(r.osm_relations) for r in items))
