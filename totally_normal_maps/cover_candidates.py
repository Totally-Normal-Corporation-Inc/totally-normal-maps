"""Collect live Wikimedia cover metadata separately from geography releases."""
import argparse
import hashlib
import html
import json
from pathlib import Path
import re
import sys
from tempfile import NamedTemporaryFile
import time
from urllib.parse import unquote, urlencode, urlsplit
from urllib.request import Request, urlopen

from .cover_catalogue import AREA_PATTERN, ITEM_PATTERN, CoverCandidate, CoverCatalogue, commons_url

MAX_BYTES = 4 * 1024 * 1024
DEFAULT_SIZE = (780, 420)
# Keep the same licence and edition. Only known secure equivalents are eligible.
SECURE_LICENSES = {
    "http://www.gnu.org/copyleft/fdl.html": "https://www.gnu.org/copyleft/fdl.html",
    "http://artlibre.org/licence/lal/en": "https://artlibre.org/licence/lal/en/",
}
PLACE_AUTHORITIES = {"ca-csd-": "P3012", "us-place-": "P774"}
US_CODE = re.compile(r"([0-9]{2})-?([0-9]{5})")


def text(value):
    return " ".join(html.unescape(re.sub(r"<[^>]*>", " ", value)).split())


def claims(entity, prop):
    for claim in entity.get("claims", {}).get(prop, []):
        if prop == "P3012" and "P582" in claim.get("qualifiers", {}):
            continue
        if claim.get("rank") != "deprecated":
            yield claim.get("mainsnak", {}).get("datavalue", {}).get("value")


def authority_code(prop, value):
    """Only the US place property permits an optional separator. Never coerce to int."""
    if prop == "P774":
        match = US_CODE.fullmatch(value) if isinstance(value, str) else None
        return "".join(match.groups()) if match else None
    return value


def validate_link(link):
    if (not isinstance(link, dict)
            or not all(isinstance(link.get(key), str) and link[key].strip()
                       for key in ("item", "property", "code"))
            or not re.fullmatch(ITEM_PATTERN, link["item"])
            or not re.fullmatch(r"P[1-9][0-9]*", link["property"])
            or not authority_code(link["property"], link["code"])):
        raise ValueError("Invalid Wikidata identity")


def validate_identities(rows):
    if not isinstance(rows, list) or not rows:
        raise ValueError("Expected a nonempty array of area identities")
    seen = set()
    for row in rows:
        validate_link(row)
        if (set(row) - {"area_id", "item", "property", "code", "former_code", "evidence", "fallback"}
                or not isinstance(row.get("area_id"), str)
                or not re.fullmatch(AREA_PATTERN, row["area_id"]) or row["area_id"] in seen):
            raise ValueError("Invalid or duplicate area identity")
        seen.add(row["area_id"])
        # The area ID determines the primary authority, not the submitted
        # property. Other namespaces keep their own reviewed identity rules.
        for prefix, prop in PLACE_AUTHORITIES.items():
            if row["area_id"].startswith(prefix):
                code = authority_code(prop, row["code"])
                if (row["property"] != prop or not code or not re.fullmatch(r"[0-9]{7}", code)
                        or row["area_id"] != prefix + code):
                    raise ValueError("Area identifier disagrees with the current authority code")
                break
        if "former_code" in row or "evidence" in row:
            validate_link({**row, "code": row.get("former_code")})
            evidence = row.get("evidence")
            if (not isinstance(evidence, str) or not re.fullmatch(r"https://[^/\s]+/\S+", evidence)
                    or urlsplit(evidence).username is not None):
                raise ValueError("A former code requires a public HTTPS evidence link")
        if "fallback" in row:
            fallback = row["fallback"]
            validate_link(fallback)
            if (set(fallback) != {"item", "property", "code", "reason"}
                    or fallback["item"] == row["item"]
                    or not isinstance(fallback["reason"], str) or not fallback["reason"].strip()):
                raise ValueError("Expected a distinct, documented fallback identity")


def match_identity(identity, entity):
    prop = identity["property"]
    values = [authority_code(prop, value) for value in claims(entity, prop)]
    if entity["id"] == identity["item"]:
        for key in ("code", "former_code"):
            expected = authority_code(prop, identity.get(key))
            if expected is not None and expected in values:
                return key
    raise ValueError(f"Geographic identity mismatch for {identity['item']}")


def references(identity, entity, report=None):
    """Require a reviewed link and an exact identifier, never a name match."""
    match = match_identity(identity, entity)
    if match == "former_code" and report is not None:
        report.update(former_code=identity["former_code"], evidence=identity["evidence"])
    seen = set()
    for field in ("P948", "P18"):
        for name in claims(entity, field):
            if (isinstance(name, str) and "|" not in name
                    and name.lower().endswith((".jpg", ".jpeg", ".png")) and name not in seen):
                seen.add(name)
                yield name, field


LICENSE_FIELDS = ("LicenseUrl", "LicenseShortName", "License", "UsageTerms", "Restrictions")
METADATA_FIELDS = ("Artist", "Credit", *LICENSE_FIELDS)
FILE_FIELDS = "|".join(METADATA_FIELDS)
# Limit the check to rights fields. Names, credits and descriptions may refer
# to unrelated things such as a photographer's address in North Carolina.
NC_CODE = re.compile(r"\b(?:by|cc)[ -]+nc\b|\b(?:attribution|by|creative commons|cc)[ -]+non[ -]?commercial\b", re.I)
NC_TERMS = re.compile(
    r"\b(?:no commercial (?:use|reuse|exploitation)|not for commercial (?:use|purposes)"
    r"|commercial (?:use|reuse) (?:is )?(?:not (?:allowed|permitted|authorized)|prohibited|forbidden)"
    r"|non[ -]?commercial (?:use |purposes )?only"
    r"|commercial use:\s*no|pas d['’]utilisation commerciale"
    r"|(?:utilisation commerciale|usage commercial) (?:est )?interdite?)\b",
    re.I,
)


def noncommercial_field(meta):
    """Identify explicit NC codes and restrictions, without inferring permission from silence."""
    for key in LICENSE_FIELDS:
        value = meta[key]
        if key == "LicenseUrl":
            value = unquote(urlsplit(value).path)
        value = re.sub(r"[\u2010-\u2015_]", "-", value)
        if NC_CODE.search(value) or NC_TERMS.search(value):
            return key
        if re.fullmatch(r"(?:nc|non[ -]?commercial)(?:[ -](?:sa|nd|use))?(?: \d\.\d)?\.?", value, re.I):
            return key
    return None


def candidate(identity, field, image, meta):
    license_url = meta["LicenseUrl"]
    license_url = SECURE_LICENSES.get(license_url, license_url)
    if license_url.startswith("http://creativecommons.org/"):
        license_url = "https://" + license_url.removeprefix("http://")
    return {
        "area_id": identity["area_id"], "item": identity["item"], "property": field,
        "source": commons_url(image["descriptionurl"], original=False),
        "image": commons_url(image["url"], original=True),
        "credit": meta["Artist"] or meta["Credit"],
        "license": meta["LicenseShortName"] or meta["UsageTerms"] or meta["License"],
        "license_url": license_url, "width": image["width"], "height": image["height"],
    }


def standard_license(photo):
    """Only suggest familiar short labels with matching Creative Commons links."""
    link = urlsplit(photo.license_url)
    if link.netloc != "creativecommons.org" or link.fragment or link.query:
        return False
    if photo.license == "CC0":
        expected = "/publicdomain/zero/1.0"
    else:
        label = re.fullmatch(r"CC (BY(?:-SA)?) (1\.0|2\.0|2\.5|3\.0|4\.0)", photo.license)
        if not label:
            return False
        expected = f"/licenses/{label[1].lower()}/{label[2]}"
    return link.path.rstrip("/") in {expected, expected + "/deed.en"}


def review(photo, byte_count, size):
    """Describe a full-bleed crop. These checks cannot clear rights or choose a focal point."""
    width, height = size
    ratio = photo.width * height / (photo.height * width)
    retained = min(ratio, 1 / ratio)
    flags = []
    if photo.width < width or photo.height < height:
        flags.append("low_resolution")
    if retained < 0.5:
        flags.append("heavy_crop")
    if re.search(r"collage|montage", unquote(photo.source), re.I):
        flags.append("possible_collage")
    if not photo.credit.strip() or re.search(
            r"\b(?:assumed|unknown|anonymous|unidentified)\b|no machine-readable|original uploader|^(?:n/?a|uploader)$",
            photo.credit.strip(), re.I):
        flags.append("check_credit")
    if not standard_license(photo):
        flags.append("check_license")
    if type(byte_count) is not int or byte_count <= 0:
        byte_count = None
    if byte_count and byte_count > 10 * 1024 * 1024:
        flags.append("large_original")
    return dict(source=photo.source, width=photo.width, height=photo.height, bytes=byte_count,
                retained_percent=round(100 * retained, 1), flags=flags)


def area_photos(identity, fetch, size, report):
    result = fetch("www.wikidata.org", action="wbgetentities", ids=identity["item"], props="claims")
    entity = result["entities"][identity["item"]]
    photos = {}
    for name, field in references(identity, entity, report):
        result = fetch("commons.wikimedia.org", action="query", titles="File:" + name,
                       prop="imageinfo", iiprop="url|size|extmetadata", redirects=1)
        pages = result["query"]["pages"]
        if not pages:
            raise ValueError("Missing Commons query result")
        for page in pages:
            if not page.get("imageinfo"):
                report["skipped"].append(dict(file=name, reason="missing_file"))
                continue
            for image in page["imageinfo"]:
                try:
                    raw = image.get("extmetadata") or {}
                    meta = {key: text(raw.get(key, {}).get("value") or "")
                            for key in METADATA_FIELDS}
                    restriction = noncommercial_field(meta)
                    if restriction:
                        report["skipped"].append(dict(file=name, reason="noncommercial",
                                                      field=restriction, value=meta[restriction]))
                        continue
                    photo = CoverCandidate.model_validate(candidate(identity, field, image, meta))
                except (KeyError, AttributeError, TypeError, ValueError):
                    # A malformed file must not discard an unrelated city's valid photos.
                    # Transport errors and mismatched geographic identities still fail the refresh.
                    report["skipped"].append(dict(file=name, reason="invalid_metadata"))
                    continue
                if photo.source not in photos:
                    detail = review(photo, image.get("size"), size)
                    detail["rights"] = {key: meta[key] for key in LICENSE_FIELDS if meta[key]}
                    photos[photo.source] = (photo, detail)
    return list(photos.values())


def collect(rows, fetch, *, size=DEFAULT_SIZE, reports=None):
    validate_identities(rows)
    for row in rows:
        record = dict(area_id=row["area_id"], item=row["item"], skipped=[])
        photos = area_photos(row, fetch, size, record)
        if not photos and "fallback" in row and not record["skipped"]:
            alternate = row["fallback"]
            record["fallback"] = alternate
            photos = area_photos(dict(alternate, area_id=row["area_id"]), fetch, size, record)
        # Put a good fit first. Preserve the banner-first source order among equal choices.
        photos.sort(key=lambda pair: bool(pair[1]["flags"]))
        record["candidates"] = [detail for _, detail in photos]
        record["suggested"] = photos[0][0].source if photos and not photos[0][1]["flags"] else None
        if "fallback" in record:
            # Do not promote another location without a separate editorial decision.
            record["suggested"] = None
        if reports is not None:
            reports.append(record)
        for photo, _ in photos:
            yield photo.model_dump()


def atomic_write(path, body):
    with NamedTemporaryFile(dir=path.parent, delete_on_close=False) as temp:
        temp.write(body)
        temp.close()
        Path(temp.name).replace(path)


def export(rows, fetch, output=None, *, report=None, size=DEFAULT_SIZE):
    if report and output and report.resolve() == output.resolve():
        raise ValueError("Report and catalogue must differ")
    reports = []
    items = list(collect(rows, fetch, size=size, reports=reports))
    for area in reports:
        if not area["candidates"]:
            print(f"No eligible photo for {area['area_id']}", file=sys.stderr)
        for issue in area["skipped"]:
            print(f"Skipped {area['area_id']} {issue['file']!r} ({issue['reason']})", file=sys.stderr)
    if not items:
        raise ValueError("No eligible photos. Previous export preserved.")
    catalogue = CoverCatalogue(schema="area-cover-candidates.v1", items=items)
    body = catalogue.encode()
    digest = hashlib.sha256(body).hexdigest()
    if report:
        audit = dict(schema="area-cover-review.v1", catalogue_sha256=digest, target_pixels=size, areas=reports)
        atomic_write(report, (json.dumps(audit, indent=2, ensure_ascii=False) + "\n").encode())
    if output is None:
        sys.stdout.buffer.write(body)
    else:
        atomic_write(output, body)
    covered = sum(bool(r["candidates"]) for r in reports)
    suggested = sum(bool(r["suggested"]) for r in reports)
    print(f"{len(items)} candidates for {covered}/{len(rows)} areas, "
          f"{suggested} suggested for review, SHA-256 {digest}", file=sys.stderr)


def target_size(value):
    if not re.fullmatch(r"[1-9][0-9]{0,4}x[1-9][0-9]{0,4}", value):
        raise argparse.ArgumentTypeError("Expected WIDTHxHEIGHT in pixels")
    return tuple(map(int, value.split("x")))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("identities", type=Path)
    parser.add_argument("--output", type=Path, help="Atomically replace this file on success (default stdout)")
    parser.add_argument("--report", type=Path, help="Separate JSON review of gaps, crops and attribution")
    parser.add_argument("--size", type=target_size, default=DEFAULT_SIZE, help="Target WIDTHxHEIGHT (default 780x420)")
    parser.add_argument("--contact", required=True, help="Public maintainer URL or email for Wikimedia")
    args = parser.parse_args()

    def fetch(host, **params):
        time.sleep(1)
        url = "https://" + host + "/w/api.php?" + urlencode(dict(params, format="json", formatversion=2))
        req = Request(url, headers={"User-Agent": f"TotallyNormalMaps/1.0 ({args.contact})"})
        with urlopen(req, timeout=20) as response:
            data = response.read(MAX_BYTES + 1)
        if len(data) > MAX_BYTES:
            raise ValueError("Oversized response")
        result = json.loads(data)
        if "error" in result:
            raise ValueError("Wikimedia lookup failed")
        return result

    paths = [p.resolve() for p in (args.identities, args.output, args.report) if p]
    if len(set(paths)) != len(paths):
        parser.error("Identity list, output and report must be different files")
    if not args.contact.strip():
        parser.error("A public maintainer contact is required")
    try:
        rows = json.loads(args.identities.read_text(encoding="utf-8"))
        export(rows, fetch, args.output, report=args.report, size=args.size)
    except (OSError, ValueError, KeyError, TypeError) as error:
        parser.exit(1, f"Cover collection failed. {error}\n")


if __name__ == "__main__":
    main()
