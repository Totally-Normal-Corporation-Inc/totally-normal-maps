# Area cover candidates

A separate, optional photo catalogue lets consumers discover new Commons files
without rebuilding boundaries. It contains public references and attribution
metadata only. Neither geography builds nor API requests contact Wikimedia.
A catalogue entry carries no publication approval.

## Sweep Canadian municipalities

The initial discovery also writes an independent [municipal link catalogue](MUNICIPAL_LINKS.md)
including primary matches without photo claims. For a fresh checkout use the
`--from-lock` procedure there. A run started with an older discovery query
needs a new directory. Never merge snapshots from different queries.

From the repository root, set `PUBLIC_CONTACT` to a public maintainer URL or
email. The following command verifies the Canadian release pinned by
`dataset.source.json`, then contacts Wikidata and Commons for public metadata.
Use a new local directory for each refresh. This command neither downloads
image files nor changes the running service.

```bash
.venv/bin/python -m totally_normal_maps.cover_sweep \
  --contact "$PUBLIC_CONTACT" --output .local/covers/ca-run-01 \
  --interim .local/population/interim-2024.csv
```

The optional [Statistics Canada interim table](https://www150.statcan.gc.ca/n1/pub/92f0009x/2024001/tbl/tbl01-eng.csv)
must match the [population source pin](../totally_normal_maps/population-2021.json).
It allows a former identifier only for a direct, one-to-one code change
(change code 7) with a matching current name and type and a retired old code.
Omit `--interim` to use current identifiers alone.

- Add `--discover-only` to stop after the national inventory. Add `--resume`
  to the original command without `--discover-only` to collect the photos
  or continue after an interruption. Keep the same dataset and interim option.
  A resume reuses the saved query results and completed lookups. Start a new
  directory to refresh them or resolve stale claims.
- `inventory.json` covers all active municipalities and statistical equivalents.
  `identities.json` lists unique matches. `unresolved-identities.json` separates
  ambiguous, historical, unmatched and special IDs. An item shared by multiple
  active areas or multiple items for a code require review. Names alone never
  establish a match.
- `national.json` selects matches with a Wikidata banner or image signal.
  The collector checks their actual claims again before requesting Commons
  metadata. An ended code, a dissolved entity or an identity mismatch cannot
  supply a new photo. A signal may refer to an unsupported file format.
- Requests run serially, at least one second apart, in batches of up to 40.
  Large requests split into smaller groups. Temporary failures use bounded
  retries. Only local operator runs make external requests.
- `coverage.json` includes counts by province and territory, the dataset version
  and the digest of the verified `candidates.json`. Only the catalogue and its
  trusted digest are needed to [enable read-only access](#enable-read-only-access).
  Keep the separate `review.json`, inventory and cache local. All valid
  candidates remain available regardless of crop or composition flags.

## Refresh a selected list

Run these commands in a local Maps development checkout with the project
environment installed. Supply a public maintainer URL or email as `PUBLIC_CONTACT`.
This explicit refresh requests live Wikidata and Commons metadata at most once
per second.

```bash
mkdir -p .local/covers
.venv/bin/python -m totally_normal_maps.cover_candidates docs/cover-identities.json \
  --contact "$PUBLIC_CONTACT" --output .local/covers/candidates.json \
  --report .local/covers/review.json --size 780x420
```

The command reports coverage and a SHA-256 digest on standard error. Without
`--output` it writes JSON to standard output. With `--output` it replaces the
destination only after collecting and validating the full export. A network
error, identity mismatch, empty catalogue or catalogue size violation fails the
refresh. Missing files and invalid photo metadata are skipped individually and
listed in the review. An area with no eligible photo is reported and omitted.
Review gaps before selecting a new snapshot. Neither omission nor rejection
revokes an existing approved image.

The [input list](cover-identities.json) maps a stable Maps `area_id` to a reviewed
Wikidata `item`, authority `property` and exact string `code`. Choose an authority
property appropriate to the jurisdiction and preserve leading zeros. Matching
requires a current, non-deprecated claim for that exact identifier. Never match
on names alone or include addresses, user data or credentials.

For Canadian municipal IDs (`ca-csd-`), use `P3012` and the seven-digit code
from the ID. For US place IDs (`us-place-`), use `P774` and the corresponding
seven digits. The collector checks both before requesting a photo.

For [US place codes](https://www.wikidata.org/wiki/Property:P774) only, `0203000`
and `02-03000` match. All seven digits matter. Use separate identity lists and
catalogues per serving release. A place and a similarly named town, district
or metro can have distinct codes.

Two optional, explicitly reviewed exceptions are available.

- For a documented renumbering, keep `code` and `area_id` current, and add
  `former_code` and an HTTPS `evidence` link. The current claim takes priority.
  For example, [Statistics Canada records Moncton’s code change](https://www150.statcan.gc.ca/n1/pub/92f0009x/92f0009x2024001-eng.pdf#page=35).
- When a confirmed place has no supported image, a curator can name a `fallback`
  containing a separate `item`, `property`, `code` and written `reason`. Both
  identities must verify. No fallback runs on an identity error, a broken file
  or a missing credit. The export keeps the original area ID and the actual
  photo-source item. The review records the alternate and never recommends it
  automatically. Inspect it for geographic relevance before use.

Example of an identity after a documented renumbering

```json
[
  {
    "area_id": "ca-csd-1327034", "item": "Q457334", "property": "P3012",
    "code": "1327034", "former_code": "1307022",
    "evidence": "https://www150.statcan.gc.ca/n1/pub/92f0009x/92f0009x2024001-eng.pdf#page=35"
  }
]
```

The [example export](cover-candidates.json) contains six references collected
on 2026-12-15 for [Gatineau](https://www.wikidata.org/wiki/Q141844),
[Ottawa](https://www.wikidata.org/wiki/Q1930) and
[Vancouver](https://www.wikidata.org/wiki/Q24639). These examples use the
Statistics Canada geographic code. They are independent of the geography bundle.

## Licence handling during collection

Both collection commands keep otherwise valid references with public domain,
regional, free-use, unfamiliar, unknown or missing licence metadata. The API
keeps the supplied short label, falling back to usage terms and then the
licence identifier. Missing information stays blank. This records what the
source supplied without inferring permission. Credit and licence review flags
only affect suggestions.

The collector skips a file when Commons metadata explicitly indicates a
non-commercial restriction. It checks the licence label, identifier, URL
path, usage terms and restrictions for NC codes such as CC BY-NC-SA and
common English and French prohibitions. It does not interpret the full file
page or every possible licence text. The review records the matching field
and text under `skipped` with reason `noncommercial`. For retained files,
`rights` in the review stores the available rights fields as plain text.
The API catalogue schema is unchanged. Refresh the catalogue to apply this
rule to an older snapshot. Existing imports are independent.

## Review photo choices

`--report` saves an optional `area-cover-review.v1` file for curators. Match its
`catalogue_sha256` to the exact export before using it. This file is separate
from the API. Its `areas` array records skipped files, gaps, exceptions,
candidate dimensions, original bytes when known, the percentage of the original
area visible after filling the target rectangle and the first unflagged source
as `suggested`. The default target is 780 × 420 pixels, equivalent to a 390 × 210
header at twice the display resolution. Use `--size WIDTHxHEIGHT` to change it.

The collector prioritizes candidates that clear all of these checks.

- The original can fill the target without upscaling and retains at least half
  its area. A filename mentioning a collage or montage calls for inspection.
- The original is at most 10 MiB when the size is known. Larger files need
  attention before delivery to small screens.
- A credit is present without obvious uncertainty markers. The licence label
  and secure link match a recognized CC BY or CC BY-SA edition (1.0, 2.0, 2.5, 3.0 or 4.0) or CC0 1.0. Other labels,
  including public domain statements without a licence link, need review.

Flagged files with valid metadata remain available for review. Where candidates
tie, banners precede general photographs. The checks cannot assess composition,
age, legal permission or suitability for a community. They never publish an image.

## Enable read-only access

Choose a reviewed export, make it readable by the API process and supply its
trusted digest separately. In the same local development checkout, with a
verified geography release available, start a new process with both settings.

```bash
MAPS_COVER_CATALOGUE=.local/covers/candidates.json \
MAPS_COVER_CATALOGUE_SHA256="$REVIEWED_SHA256" \
  .venv/bin/maps api --dataset .local/releases/canada
```

For the separate US process, use `US_MAPS_COVER_CATALOGUE` and
`US_MAPS_COVER_CATALOGUE_SHA256`. Both the standalone and bundled US server
read these settings. Its route is `/us/v1/cover-candidates` under the shared
mount or `/v1/cover-candidates` standalone. It uses the US service’s own tokens
and release. A catalogue for another release with unknown areas will fail checks.

The server checks the exact bytes, format, links, size (16 MiB maximum) and
membership of every area in the loaded geography release. It reads the file once
at startup. To refresh, select the next file and digest and restart the API.
Existing processes retain their verified snapshot. No scheduled collection or
automatic publication runs in the server.

## Read the catalogue

Use the [standard API authentication](API.md) for `GET /v1/cover-candidates`.
`HEAD` returns the same headers without the body. There are no query parameters.

- A successful response includes a quoted `ETag` for the exact export. Save that
  value after a successful import. Send it in `If-None-Match` on later reads.
  A `304` means the catalogue is unchanged.
- `If-Match` pins the geography version from `X-Maps-Dataset-Version`. A mismatch
  returns `412` before checking the catalogue version.
- `404` means the optional catalogue is disabled. `503` means it was configured
  but could not be verified. Keep prior imports in either case. Geographic
  lookups remain available when this optional catalogue fails.

The `area-cover-candidates.v1` JSON object has `schema` and `items`. Each item
includes `area_id`, `item`, `property` (`P948` banner or `P18` image),
`source` (Commons file page), `image` (original JPEG or PNG), `width`, `height`,
`credit`, `license` and `license_url`. The collector removes known Wikimedia
tracking parameters, preserves encoded filenames and uses HTTPS for Creative
Commons links and recognized legacy GNU and Free Art licence URLs. Missing credit or licence fields remain blank.

Treat all metadata as untrusted text. Review the file page, geographic match,
author, terms and suitability for cropping before use. An assumed author, as in
the Hull sunset example, needs verification. Consumers handle any approval,
download, attribution display, image processing and storage separately.
