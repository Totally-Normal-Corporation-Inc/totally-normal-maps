"""Resumable Wikimedia metadata requests for one local cover snapshot."""
import gzip
import hashlib
from io import BytesIO
from http.client import IncompleteRead
from itertools import batched
import json
from pathlib import Path
import sys
import time
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from .cover_candidates import FILE_FIELDS, MAX_BYTES, atomic_write, references, validate_identities

BATCH_SIZE = 40
WIKIDATA = "www.wikidata.org"
COMMONS = "commons.wikimedia.org"


class TooLarge(ValueError):
    pass


def retry_delay(headers, delay):
    wait = headers.get("Retry-After", "")
    if not wait:
        return delay
    if not wait.isdecimal() or len(wait) > 6 or int(wait) > 300:
        raise ValueError(f"Stop and honour Wikimedia Retry-After: {wait[:80]}")
    return max(delay, int(wait))


def request_json(host, contact, **params):
    if (not contact.isascii() or not contact.isprintable() or len(contact) > 240
            or not (contact.startswith(("https://", "http://")) or "@" in contact)):
        raise ValueError("Provide a public contact URL or email in the User-Agent")
    if host not in (WIKIDATA, COMMONS, "query.wikidata.org"):
        raise ValueError("Expected a public contact and Wikimedia host")
    if host == "query.wikidata.org":
        endpoint = "sparql"
    else:
        endpoint = "w/api.php"
        params.update(formatversion=2, maxlag=5)
    url = f"https://{host}/{endpoint}?" + urlencode(dict(params, format="json"))
    if len(url) > 7500:
        raise TooLarge("Long Wikimedia request")
    req = Request(url, headers={"User-Agent": f"TotallyNormalMapsBot/1.0 ({contact})",
                                "Accept-Encoding": "gzip"})
    limit = 12 * 1024 * 1024 if endpoint == "sparql" else MAX_BYTES
    for attempt in range(4):
        time.sleep(1)
        delay = 5 * 2**attempt
        try:
            started = time.monotonic()
            with urlopen(req, timeout=75) as response:
                headers = getattr(response, "headers", {})
                body = response.read(limit + 1)
            if len(body) <= limit and headers.get("Content-Encoding", "").lower() == "gzip":
                with gzip.GzipFile(fileobj=BytesIO(body)) as compressed:
                    body = compressed.read(limit + 1)
            if time.monotonic() - started > 1:
                time.sleep(5)
            if len(body) > limit:
                raise TooLarge("Oversized Wikimedia response")
            result = json.loads(body)
            if "error" not in result:
                return result
            delay = retry_delay(headers, delay)
            if result["error"]["code"] not in ("maxlag", "ratelimited", "readonly"):
                raise ValueError(f"Wikimedia error: {result['error']['code']}")
        except HTTPError as exc:
            exc.close()
            if endpoint == "sparql" and exc.code >= 500:
                hint = exc.headers.get("Retry-After", "")[:80]
                more = f" Honour any longer Retry-After: {hint}" if hint else ""
                raise ValueError("Query service unavailable. Wait at least 15 minutes before retrying." + more) from exc
            if exc.code == 414:
                raise TooLarge("Long Wikimedia request") from exc
            if exc.code not in (429, 500, 502, 503, 504):
                raise
            delay = retry_delay(exc.headers, delay)
        except (OSError, IncompleteRead):
            if attempt == 3:
                raise
        if attempt < 3:
            print(f"Retrying {host} in {delay}s", file=sys.stderr)
            time.sleep(delay)
    raise ValueError(f"{host} unavailable after retries. Wait at least {delay}s before resuming.")


def entity_batch(fetch, keys):
    result = fetch(WIKIDATA, action="wbgetentities", ids="|".join(keys), props="claims")
    for key in keys:
        entity = result["entities"][key]
        if entity.get("id") != key or "claims" not in entity:
            raise ValueError(f"Missing identity {key}")
        # Cache only the claims used by the Canadian collector.
        claims = {p: entity["claims"][p] for p in ("P3012", "P18", "P948", "P576") if p in entity["claims"]}
        yield key, {"entities": {key: {"id": key, "claims": claims}}}


def file_batch(fetch, keys):
    result = fetch(COMMONS, action="query", titles="|".join(keys), prop="imageinfo",
                   iiprop="url|size|extmetadata", redirects=1,
                   iiextmetadatafilter=FILE_FIELDS)
    query = result["query"]
    pages = {p["title"]: p for p in query["pages"]}
    aliases = {entry["from"]: entry["to"] for field in ("normalized", "redirects")
               for entry in query.get(field, [])}
    for key in keys:
        title = key
        seen = set()
        while title in aliases and title not in seen:
            seen.add(title)
            title = aliases[title]
        if title not in pages:
            raise ValueError(f"Missing Commons result for {key}")
        yield key, {"query": {"pages": [pages[title]]}}


class Snapshot:
    """Populate a fresh directory per refresh. Reuse it only to resume that run."""

    def __init__(self, root: Path, fetch):
        self.root = root
        self.fetch = fetch
        self.root.mkdir(exist_ok=True, parents=True)

    def path(self, key):
        # An older cached projection can omit explicit use restrictions.
        if key.startswith("File:"):
            key = FILE_FIELDS + ":" + key
        return self.root / (hashlib.sha256(key.encode()).hexdigest() + ".json")

    def save_batch(self, batch, keys):
        try:
            for key, data in batch(self.fetch, keys):
                atomic_write(self.path(key), json.dumps(data, ensure_ascii=False).encode())
        except TooLarge:
            if len(keys) == 1:
                raise
            mid = len(keys) // 2
            self.save_batch(batch, keys[:mid])
            self.save_batch(batch, keys[mid:])

    def fill(self, batch, keys):
        missing = [k for k in dict.fromkeys(keys) if not self.path(k).exists()]
        completed = 0
        for n, group in enumerate(batched(missing, BATCH_SIZE)):
            self.save_batch(batch, group)
            completed += len(group)
            if n % 5 == 0 or completed == len(missing):
                print(f"{batch.__name__}: {completed}/{len(missing)}", file=sys.stderr, flush=True)

    def prepare(self, rows):
        validate_identities(rows)
        if any(not row["area_id"].startswith("ca-csd-") or "fallback" in row for row in rows):
            raise ValueError("Expected Canadian municipal identities without fallback")
        self.fill(entity_batch, (r["item"] for r in rows))
        titles = []
        for row in rows:
            key = row["item"]
            entity = self(WIKIDATA, ids=key)["entities"][key]
            if any(c.get("rank") != "deprecated" for c in entity["claims"].get("P576", [])):
                raise ValueError(f"Check dissolution claim for {key}")
            titles.extend("File:" + name for name, _ in references(row, entity))
        self.fill(file_batch, titles)

    def __call__(self, host, **params):
        key = params["ids"] if host == WIKIDATA else params["titles"]
        return json.loads(self.path(key).read_bytes())
