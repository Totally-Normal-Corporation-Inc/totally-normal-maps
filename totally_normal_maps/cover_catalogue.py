"""Validated, independent Commons photo references. No network or image access."""
import hashlib
import json
from pathlib import Path
import re
from typing import Literal, Self
from urllib.parse import parse_qsl, unquote, urlsplit

from pydantic import BaseModel, ConfigDict, Field, model_validator

MAX_CATALOGUE_BYTES = 16 * 1024 * 1024
TRACKING_KEYS = {"utm_source", "utm_campaign", "utm_content"}
AREA_PATTERN = r"^[a-zA-Z0-9_.-]{1,100}$"
ITEM_PATTERN = r"^Q[1-9][0-9]*$"


def commons_url(value: str, *, original: bool) -> str:
    """Strip only known imageinfo tracking. Preserve the exact encoded file path."""
    if not value.isprintable() or any(c.isspace() for c in value) or "#" in value:
        raise ValueError("Invalid Commons URL")
    parts = urlsplit(value)
    host = "upload.wikimedia.org" if original else "commons.wikimedia.org"
    prefix = r"/wikipedia/commons/[0-9a-f]/[0-9a-f]{2}/" if original else r"/wiki/File:"
    if (parts.scheme != "https" or parts.netloc != host
            or not re.fullmatch(prefix + r"[^/]+", parts.path)
            or re.search(r"%(?![0-9a-fA-F]{2})", parts.path)):
        raise ValueError("Expected a Commons file page or original upload")
    filename = unquote(parts.path.rsplit("/", 1)[1], errors="strict")
    if not filename.isprintable() or "/" in filename or "\\" in filename or filename in {".", ".."}:
        raise ValueError("Invalid Commons filename")
    for key, _ in parse_qsl(parts.query, keep_blank_values=True, strict_parsing=True, max_num_fields=8):
        if key not in TRACKING_KEYS:
            raise ValueError("Unexpected Commons URL parameter")
    return parts._replace(query="").geturl()


class CoverCandidate(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    area_id: str = Field(pattern=AREA_PATTERN)
    item: str = Field(pattern=ITEM_PATTERN)
    property: Literal["P948", "P18"]
    source: str
    image: str
    credit: str
    license: str
    license_url: str
    width: int = Field(gt=0)
    height: int = Field(gt=0)

    @model_validator(mode="after")
    def check_links(self) -> Self:
        if (commons_url(self.source, original=False) != self.source
                or commons_url(self.image, original=True) != self.image):
            raise ValueError("Catalogue links must be canonical")
        title = unquote(self.source.split("/wiki/File:", 1)[1]).replace(" ", "_")
        filename = unquote(self.image.rsplit("/", 1)[1]).replace(" ", "_")
        if title != filename or not filename.lower().endswith((".jpg", ".jpeg", ".png")):
            raise ValueError("File page and original image must identify the same supported file")
        if self.license_url:
            link = urlsplit(self.license_url)
            if (link.scheme != "https" or not link.hostname or link.username is not None
                    or "\\" in self.license_url or not self.license_url.isprintable()
                    or any(c.isspace() for c in self.license_url)):
                raise ValueError("Invalid license URL")
        return self


class CoverCatalogue(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    contract: Literal["area-cover-candidates.v1"] = Field(alias="schema")
    items: list[CoverCandidate] = Field(min_length=1)

    @model_validator(mode="after")
    def check_unique(self) -> Self:
        identities = {}
        sources = set()
        for row in self.items:
            if identities.setdefault(row.area_id, row.item) != row.item:
                raise ValueError("Conflicting Wikidata identities for one area")
            key = (row.area_id, row.source)
            if key in sources:
                raise ValueError("Duplicate area and photo")
            sources.add(key)
        return self

    def encode(self) -> bytes:
        data = json.dumps(self.model_dump(by_alias=True), ensure_ascii=False, indent=2)
        body = (data + "\n").encode("utf-8")
        if len(body) > MAX_CATALOGUE_BYTES:
            raise ValueError("Cover catalogue exceeds the response limit")
        return body


def load_catalogue(path: Path, digest: str, areas) -> tuple[bytes, str]:
    """Read once at startup, separate from the geography manifest."""
    with path.open("rb") as stream:
        body = stream.read(MAX_CATALOGUE_BYTES + 1)
    if len(body) > MAX_CATALOGUE_BYTES or hashlib.sha256(body).hexdigest() != digest:
        raise ValueError("Oversized cover catalogue or incorrect SHA-256")
    catalogue = CoverCatalogue.model_validate_json(body)
    if catalogue.encode() != body:
        raise ValueError("Expected the canonical cover catalogue export")
    if any(row.area_id not in areas for row in catalogue.items):
        raise ValueError("Cover catalogue contains areas outside the serving release")
    return body, f'"{digest}"'
