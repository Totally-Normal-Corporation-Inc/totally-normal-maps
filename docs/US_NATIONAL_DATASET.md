# US national Census release

The national release covers the 50 states and the District of Columbia. The authenticated summary at `GET /v1/datasets/current/summary` lists supported FIPS codes by layer and gives the number of state, county and place records in each jurisdiction in `area_counts_by_statefp`. Place IDs cover Census incorporated places and census-designated places (CDPs). Rural locations can have a state and county with an empty place list. County subdivisions, including many New England towns, are outside the three-layer contract. Census retains the original class and functional status of every published feature. [2026 Census geographic concepts](https://www2.census.gov/geo/pdfs/maps-data/data/tiger/tgrshp2026/TGRSHP2026_TechDoc_Ch4.pdf) · [Census class codes](https://www.census.gov/library/reference/code-lists/class-codes.html)

Puerto Rico, American Samoa, Guam, the Northern Mariana Islands, the US Virgin Islands and the US Minor Outlying Islands are outside this edition. Adding territories requires a separate review of their place and county equivalents and coordinate operations. A point outside the footprint, or a circle extending into unsupported land or water, returns HTTP 409 with `coverage_incomplete`, reason `outside_pilot_coverage`, and no results. The historical reason code refers to the active release’s footprint. Cross-state circles wholly inside the footprint return paginated places under US calculation revision 1. The display capability continues to list its five supported DC-area selections. [Point, reach and display contracts](US_PILOT_CONTRACT.md)

For radius searches, the [compact circle option](CIRCLE_API.md#compact-id-pages)
returns up to 1,000 place IDs per calculation. The US query uses `layer=census`
and `level=place`, with US calculation revision 1.

## Search places and metro areas

The pinned 2026 national release lists **32,071 Census places** (19,514 incorporated places and 12,557 census-designated places), **387 metropolitan areas**, and **538 micropolitan areas**. The catalogue also lists one curated display group. The offline acceptance command below reconciles every published place and statistical group with the national database.

Use the authenticated US summary at `/us/v1/datasets/current/summary`. Follow its `links.areas` and `links.display_groups` when `operations.area_catalogue` and `operations.group_catalogue` are present. These operations use revision 1. The same endpoints work without the `/us` prefix in a standalone service. Examples below use the shared mount.

| GET or HEAD | What the result contains |
| --- | --- |
| `/us/v1/cover-candidates` | Optional [photo catalogue](COVER_CANDIDATES.md) for review, independently pinned to a file for this US release. |
| `/us/v1/areas?level=place&q=Portland` | Incorporated places and census-designated places whose name or ID contains Portland. Results have distinct place and state IDs. |
| `/us/v1/areas?level=place&kind=incorporated_place&parent_id=us-state-41` | Incorporated places in Oregon. Use `kind=census_designated_place` for CDPs. |
| `/us/v1/areas/us-place-4159000` | The Portland, Oregon record, including county and statistical group IDs. The same ID is returned by point lookup. |
| `/us/v1/display-groups/?kind=metropolitan&q=Portland` | Named metro areas, including Portland–Vancouver–Hillsboro across Oregon and Washington. |
| `/us/v1/display-groups/?kind=micropolitan&state_id=us-state-41` | Micropolitan areas with at least one Oregon member county. |
| `/us/v1/areas?level=place&within_id=us-cbsa-38900` | The place records related to that metro, with pagination. |

Area search accepts `level=state|county|place`, `kind`, `layer=census`, `q`, `parent_id` and `within_id`. It returns published names, names with legal/statistical type, state name and ID, browse parent, related county and CBSA IDs, any assignment-unavailability reason and whether the place has a prepared display package. Counties and places both have their state as browse parent. Use `within_id` to browse the places related to a county, the counties and places of a CBSA, or the places of a curated group. Group search accepts `kind=metropolitan|micropolitan|curated`, `state_id` and `q`. Both searches match substrings without case or accent distinctions, and sort by normalized name then stable ID. The area detail envelope uses `area` and both version fields.

Census metropolitan and micropolitan statistical areas (CBSAs) have stable IDs of the form `us-cbsa-38900`. Each group lists its member counties, their states and every Census place with a verified positive-area relationship to any member county. A multi-county place may appear in multiple CBSAs. Places outside CBSAs remain searchable, and an empty place list in point lookup can be correct in a rural location. A group's `place_ids` are related places across the entire statistical area, including suburbs. For a curated group, `county_ids` locates its selected places. Official CBSA names and types come from the same-vintage Census Gazetteer, joined to the published counties by CBSA code. The summary identifies this source in `cbsa_source`. This edition covers 50 states and DC. [2026 Census Gazetteer](https://www.census.gov/geographies/reference-files/time-series/geo/gazetteer-files.2026.html) · [Reviewed source and derived inventory checksums](../us_maps/cbsa-2026.json)

Read `map.status` before requesting a display. A ready group gives `map.anchor_id` for the existing place display-package route and `map.bbox` for the group. For an official CBSA in this release, `map.status` is `unsupported`, `map.reason` is `package_not_built`, and both fields for the anchor and bounds are null. The curated Washington, DC core has a ready five-place package. Older pilot releases list only their covered areas and any curated group they actually prepared.

Lists return `dataset_version`, `catalogue_version`, `total`, `offset`, `limit`, `next_offset` and `items`. Area pages default to 100 items and accept up to 500. Group pages default to 10 and accept up to 25. Pages fit 256 KiB by returning fewer whole records when needed. Follow `next_offset` until null. Authenticate with the server-side US bearer token. Send `If-Match: "<dataset_version>"` on every continuation (428 if absent). For imports also send `If-Catalogue-Version: <catalogue_version>` from the summary to bind the exact metadata edition. Either stale pin returns 412. GET and HEAD share ETag and length, authorized `If-None-Match` supports 304 and responses use private, no-store. Unknown IDs return 404 and unsupported or repeated parameters return 422.

The national image contains a checksummed, offline CBSA name table. Its source and derived checksums are independent of the geometry release. The catalogue fingerprint also binds the data manifest, effective group records and contract revision. Deploy the US-enabled image with its pinned database through the existing shared-stack workflow. A refreshed Gazetteer requires a matching boundary vintage and reviewed checksums. To reproduce the name table from the reviewed local ZIP and reconcile the complete HTTP inventory against an unpacked national release, run the following commands.

```sh
python tools/prepare_us_cbsa.py .local/us-national/2026_Gaz_cbsa_national.zip .local/us-national/cbsa-rebuilt.tsv
cmp .local/us-national/cbsa-rebuilt.tsv us_maps/cbsa-2026.tsv
python -m us_maps.acceptance .local/us-national/candidate --catalogues
```

### Interactive place search

Use `/us/v1/areas?level=place&search_mode=ranked&q=Portland%2C%20OR`
for exact, prefix and substring name matches in that order. State names
and postal abbreviations can qualify a place. Accents and punctuation fold
to comparable words. Only complete IDs match in ranked mode. Filters apply
before ranking and ties use catalogue order. Repeat the same mode and query
when paging. Exports can keep the default `catalogue` mode.

## Verify or export state and place assignments

Assignment rule `us-state-place.v1` derives a single state and an optional place from the same full polygons and coverage checks as `POST /us/v1/lookup`. A single state with no unique place in that state produces `place: null`. Multiple covering states produce `ambiguous_state`. Outside the footprint and uncertain place geometry use the existing reasons `outside_pilot_coverage` and `uncertain_place_geometry`. A successful place ID belongs to the selected state's catalogue for the pinned release. The single-point API continues to return every covering ID, including multiple states at a shared boundary.

### Offline answers

The following command requires a verified US release directory, its expected manifest SHA-256, one or more private UTF-8 JSON Lines input files and a new private output directory. Input compression is detected from gzip's file signature. Supply the same dataset pin the consumer will validate at import.

```sh
python -m us_maps.assignment --dataset "$US_RELEASE_DIR" --version "$US_DATASET_VERSION" \
  --output "$PRIVATE_OUTPUT_DIR" "$PRIVATE_INPUT_DIR"/part-*.jsonl.gz
```

Each input line has exactly `id` (an opaque string), `latitude` and `longitude` (finite WGS84 numbers). The tool writes `answers.jsonl.gz` and `manifest.json`. Each distinct ID has exactly one answer in first-seen order. Assigned lines have exactly `id`, `state`, `place`. Unresolved lines have exactly `id`, `unresolved`. Matching repeated IDs coalesce across input files. Conflicting answers for the same ID, a malformed row or an unreadable input aborts the delivery. Row diagnostics identify the input number and line. Manifest keys are `dataset_version`, `assignment_rule_revision` (string), and `rows` (number of answer lines). Files are staged privately and the completed directory is renamed into place. Failed runs can be retried with the original inputs. The source command and the US service image both contain the tool.

### Batch verify

For authenticated `POST /us/v1/lookup/verify`, send a quoted `If-Match` with the active US dataset version. The request contains 1–100 points, each with a unique string ID of 1–64 characters, coordinates, and both caller-held fields. State and place are nullable. Syntactically valid historical IDs can be supplied even when absent from today's catalogue.

```json
{"points":[{"id":"sample","latitude":41.824,"longitude":-71.412,"state":null,"place":null}]}
```

The result contains `dataset_version`, `checked`, `changed` and `invalid`. Changed answers have the same two exact shapes as offline answer lines, in input order. A valid row whose pair agrees is omitted, including an unresolved row sent with two nulls. A formerly assigned row that becomes unresolved returns its ID and reason. Invalid rows return zero-based `index`, a usable `id` when available, and `reason`. The reasons are `invalid_id`, `duplicate_id` (every occurrence), and `invalid_point`. Each input counts exactly once in either `checked` or `invalid`. A service or integrity failure fails the whole request and a partial result must never be applied.

Authenticate with the US server-side token. Missing pins return 428, stale or unquoted pins 412, malformed envelopes and unsupported parameters 422, oversized bodies 413, and request/concurrency limits 429 with `Retry-After`. The limit is one active verify per serving process with the existing 128 KiB request cap and ordinary consumer quota. Clients should use one in-flight request and obey their own shared request budget.

### Release comparison

The active US summary advertises `operations.lookup_verify = 1`, `previous_version` and `changed_states`. The latter contains stable IDs such as `us-state-41`. An empty list means assignments agree throughout the two compared releases. A null list means there is no complete, compatible comparison. The predecessor comes from the reviewed lock; an unrecognized or rollback selection with no known predecessor reports null for both fields. Historical pins are not served through `If-Match`.

Only skip assigned rows when the consumer's version exactly equals `previous_version` and `changed_states` is a list. Recheck previously stateless venues. Otherwise verify every row against the new pin. Keep the last complete consumer snapshot until the entire new one is ready. If a pin becomes stale midway through, restart or recompute the selection against a single new version.

The release image contains reviewed, checksummed predecessor assignment fingerprints. At startup the worker compares those with the verified current database once. The fingerprints include state and place IDs, full assignment geometry and availability reasons. A moved, new or removed state's old and new extents also mark potentially affected neighbours, including old state IDs. Extent comparison deliberately permits extra states. A label, display or county-only update can produce an empty list. A changed assignment rule requires a new rule revision and dataset version.

For future releases, generate the outgoing baseline **with the outgoing assignment implementation** before changing rules, then carry its record into the next image's `us_maps/assignment-baselines.json`. During release review reproduce the baseline from the verified outgoing bundle, compare it with the checked-in record, and verify that the new lock's `previous` pin names the outgoing release. The generator accepts repeated `--release DIRECTORY PIN` pairs for releases with the same rule revision. Keep a record for the active version for the following transition. Missing or incompatible evidence triggers full verification.

```sh
python -m us_maps.assignment_changes --release "$OUTGOING_DIR" "$OUTGOING_PIN" \
  --output "$REVIEW_DIR/assignment-baselines.json"
```

## Inputs and reproduction

The source lock covers 53 official 2026 TIGER/Line archives, one national state file, one national county file and 51 place files. The boundary date is January 1, 2026. Each entry pins the official URL, byte length and SHA-256. The builder checks the pins before reading features and checks every jurisdiction's counts against the lock. Source attribution travels with the dataset. [Census release](https://www.census.gov/geographies/mapping-files/2026/geo/tiger-line-file.html) · [Reviewed input lock and per-layer inventory](../us_maps/tiger2026-national.json)

From the repository root, acquire the inputs once in an ignored directory. The following commands assume Bash, jq, curl and the repository Python environment. Build, verification and real-data acceptance then run offline. Choose a fresh destination for each build.

```sh
set -e
mkdir -p .local/us-national/tiger2026
while IFS= read -r url; do
  target=".local/us-national/tiger2026/${url##*/}"
  if [ ! -f "$target" ]; then
    curl -fLSs --retry 2 "$url" -o "$target.download"
    mv "$target.download" "$target"
  fi
done < <(jq -r '.files[].url' us_maps/tiger2026-national.json)
.venv/bin/python -m us_maps.national .local/us-national/tiger2026 .local/us-national/candidate
.venv/bin/python -m us_maps.pilot verify .local/us-national/candidate \
  --version "$(jq -r .current.manifest_sha256 us_maps/dataset.lock.json)"
.venv/bin/python -m us_maps.acceptance .local/us-national/candidate
.venv/bin/python -m tools.benchmark_us_national .local/us-national/candidate
.venv/bin/python -m unittest tests.test_us_national tests.test_us_lookup tests.test_us_deployment
```

The build verifies that counties partition each state and that positive-area county memberships cover every place. It retains one identity for a multi-county city. An independent city must have a matching county footprint. Other incorporated places receive an equivalent-role link when the county has consolidated-government class H6 and the two full polygons coincide. A county-subdivision role on its own confers no county equivalence. Connecticut planning regions, Louisiana parishes and Alaska census areas are county equivalents in this edition.

Assignment coordinates are stored in WGS84. The build applies the pilot's identity operation EPSG:1188 in the contiguous states and mainland Alaska. Hawaii uses EPSG:1252. Aleutian vertices south of 54.34° N at or west of 164.84° W, including positive-longitude islands, use EPSG:1251. These are fixed, offline datum approximations. The regional rule extends to offshore parts of those island groups. TIGER positional accuracy and datum uncertainty matter near a boundary. The circle predicate's numerical tolerance describes the calculation on these stored polygons. It does not establish survey accuracy. The original NAD83 source bytes remain pinned.

County and place search uses a SQLite R*Tree with a bounding box for each polygon component. A lookup reads candidate WKB from the local, immutable database and applies the full polygon predicate. Alaska's islands on opposite sides of the dateline have separate index entries. The API deduplicates the IDs when two search windows reach the same area. The dissolved coverage footprint is computed during building. The full verifier compares every stored envelope against its assignment polygon and checks that the sealed footprint equals the union of the states.

## Jurisdiction inventory

Each row has one state or federal district. County totals include equivalents. The place columns count the two TIGER place feature classes. The release's inventory lists every unavailable assignment separately.

| FIPS | Jurisdiction | Counties and equivalents | Incorporated places | CDPs |
|---|---|---:|---:|---:|
| 01 | Alabama | 67 | 465 | 130 |
| 02 | Alaska | 30 | 149 | 206 |
| 04 | Arizona | 15 | 92 | 375 |
| 05 | Arkansas | 75 | 501 | 125 |
| 06 | California | 58 | 483 | 1,139 |
| 08 | Colorado | 64 | 273 | 212 |
| 09 | Connecticut | 9 | 30 | 185 |
| 10 | Delaware | 3 | 57 | 22 |
| 11 | District of Columbia | 1 | 1 | 0 |
| 12 | Florida | 67 | 411 | 547 |
| 13 | Georgia | 159 | 538 | 138 |
| 15 | Hawaii | 5 | 0 | 163 |
| 16 | Idaho | 44 | 199 | 36 |
| 17 | Illinois | 102 | 1,294 | 167 |
| 18 | Indiana | 92 | 566 | 408 |
| 19 | Iowa | 99 | 939 | 87 |
| 20 | Kansas | 105 | 626 | 114 |
| 21 | Kentucky | 120 | 415 | 138 |
| 22 | Louisiana | 64 | 305 | 179 |
| 23 | Maine | 16 | 23 | 132 |
| 24 | Maryland | 24 | 157 | 379 |
| 25 | Massachusetts | 14 | 58 | 190 |
| 26 | Michigan | 83 | 533 | 212 |
| 27 | Minnesota | 87 | 856 | 60 |
| 28 | Mississippi | 82 | 300 | 127 |
| 29 | Missouri | 115 | 947 | 134 |
| 30 | Montana | 56 | 127 | 370 |
| 31 | Nebraska | 93 | 528 | 65 |
| 32 | Nevada | 17 | 19 | 119 |
| 33 | New Hampshire | 10 | 13 | 87 |
| 34 | New Jersey | 21 | 324 | 377 |
| 35 | New Mexico | 33 | 105 | 423 |
| 36 | New York | 62 | 594 | 699 |
| 37 | North Carolina | 100 | 552 | 233 |
| 38 | North Dakota | 53 | 355 | 51 |
| 39 | Ohio | 88 | 923 | 342 |
| 40 | Oklahoma | 77 | 600 | 246 |
| 41 | Oregon | 36 | 241 | 185 |
| 42 | Pennsylvania | 67 | 1,012 | 990 |
| 44 | Rhode Island | 5 | 8 | 28 |
| 45 | South Carolina | 46 | 271 | 204 |
| 46 | South Dakota | 66 | 310 | 175 |
| 47 | Tennessee | 95 | 345 | 159 |
| 48 | Texas | 254 | 1,230 | 634 |
| 49 | Utah | 29 | 255 | 79 |
| 50 | Vermont | 14 | 40 | 140 |
| 51 | Virginia | 133 | 227 | 473 |
| 53 | Washington | 39 | 281 | 358 |
| 54 | West Virginia | 55 | 229 | 210 |
| 55 | Wisconsin | 72 | 608 | 199 |
| 56 | Wyoming | 23 | 99 | 106 |
| | **Total** | **3,144** | **19,514** | **12,557** |

## Local acceptance and packaging

Two builds from the pinned 238,010,725 bytes of source archives produced the same manifest on December 4, 2026. The national dataset version is `700096714fea1695e4c2ddb0c5582b4fcedb2f59f3ba4a5dd2318f8e7931768c`. The seven files total 407,838,547 bytes. The 407,764,992-byte catalogue fits the 512 MiB single-file limit and the release fits the 1 GiB aggregate limit. One manifest and one catalogue support cross-state queries and rollback without coordinating state shards. [US lock](../us_maps/dataset.lock.json) · [Build and image rehearsal](US_DEPLOYMENT.md)

Across 35,266 areas, the build verified 33,532 positive-area place/county links, 1,330 multi-county places and 61 coextensive place/county role pairs. Every inventoried area has a valid full assignment polygon. The search index contains 46,924 county and place component envelopes. The five-place DC display file retains its pilot SHA-256 and its gzip bytes. This inventory establishes coverage of the selected Census layers for the pinned vintage.

| Build | Elapsed, including verification | Peak builder RSS |
|---|---:|---:|
| First candidate | 302.87 s | 251,620 KiB |
| Independent repeat | 317.42 s | 251,432 KiB |

Builds used local source archives on x86-64 Linux, Intel Core i5-3210M, four logical CPUs, 15.5 GiB RAM, Python 3.14.7, SQLite 3.53.4, Shapely 2.1.2 and pyproj 3.7.2. Other local checks ran during builds. One earlier layout stored WKB in the primary-key tree. Its foreign-key check took 77.93 s. Giving identities a separate compact index reduced that check to 0.36 s while retaining the same integrity checks.

Acceptance includes both sides of Farmville, VA, the rural Wyoming and Massachusetts examples, Hartford's planning region, Urban Honolulu CDP, and Aleutians West Census Area at both positive and negative longitude. Adak and the Attu reference point both return the expected 1 km reach. The Attu point itself is outside Attu Station CDP, while its circle intersects the CDP. An 80 km circle across the dateline that includes open water fails coverage. The Hughesville 80 km query reproduces the independently checked 400 place IDs across eight pages. The Carroll County query crosses the former pilot boundary and includes Pennsylvania. The Detroit–Windsor circle and probes in the five inhabited territories return 409.

The read-only image rehearsal passed for two authenticated US consumers at one loopback endpoint. A candidate with an incorrect manifest failed to start while the pilot served requests. The verified national image then served the Hartford check. Rolling back restored the pilot’s 409 for Hartford and rejected the national pin. US and Canadian credentials remained isolated. The separate Canadian instance reported its pinned version before and after the switch. The rehearsal used these local image IDs.

| Selection | Local Docker image ID |
|---|---|
| National candidate | `sha256:cd76222f928b895ae5d7cc4b783f2b501feb1997deb1687fcec0621110fc2f21` |
| Retained display-enabled pilot | `sha256:e9474fdcbdc805299b27ec33fb831d6182ea6ef03d40ff097a727a210bcc2c52` |

### One-worker query measurements

After the builds and container rehearsal finished, a fresh worker took **3.01 s** to enter application readiness and peaked at **158,600 KiB RSS** during startup (171,084 KiB across the full run). This measures the application lifespan, after Python imports. The OS page cache was warm. The benchmark used authenticated in-process HTTP, one request at a time, one first request per row followed by 20 repetitions. Circle timings include classification, pagination and returning the first 100-item page. Each subsequent page recalculates reach under the pinned dataset. Network transport, browser rendering and proxy overhead are outside this measurement.

| Operation | First request | Warm median | Warm p95 |
|---|---:|---:|---:|
| Alexandria point | 13.6 ms | 10.1 ms | 12.7 ms |
| Aleutians West point | 7.9 ms | 7.0 ms | 8.3 ms |
| Hughesville 80 km circle | 614.5 ms | 574.7 ms | 638.0 ms |
| Carroll County 80 km circle | 524.9 ms | 534.2 ms | 565.4 ms |

The initial milestone acceptance passed 385 repository tests, including 26 focused US tests. Real-data examples, reproducible builds, container promotion and rollback are separate from those synthetic CI checks.
