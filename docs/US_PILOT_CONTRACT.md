# US pilot geography contract

The national release extends point and place-circle coverage to the 50 states and DC under the same request and pagination contracts. Its summary publishes jurisdiction counts, and its outside-footprint reason is `outside_pilot_coverage`. The examples below describe the three-jurisdiction pilot. [National coverage and acceptance](US_NATIONAL_DATASET.md)

Revision 1 covers the District of Columbia, Maryland and Virginia. The local read-only API serves the verified dataset through the summary, point lookup and circle routes below. The display-enabled release also serves the five-place group described below. [Roadmap](US_MAPS_ROADMAP.md) · [Build and inventory](US_PILOT_DATASET.md)

## What a consumer can select

A US area ID is `us-<level>-<GEOID>` with leading zeros preserved. The three levels are `state` (two digits), `county` (five) and `place` (seven). The state layer includes DC. The county layer includes independent cities and the DC county equivalent. A place is either an incorporated place or a census-designated place (CDP). The latter is a named statistical community. Each ID carries its source GEOID, fully qualified GEOID, geography type, and the dataset's boundary vintage. Retain the ID across name or shape updates when the Census identity continues. Review changed, retired or reassigned codes at each vintage change and record successors explicitly. [Census identifiers](https://www.census.gov/programs-surveys/geography/guidance/geo-identifiers.html) · [Census-designated places](https://www.census.gov/programs-surveys/bas/information/cdp.html)

States are the browsing parents of both counties and places. A separate relationship makes a place discoverable from every county with which it shares positive area. A line or point of contact contributes no membership. Arlington CDP and Arlington County have separate roles. Alexandria has a place ID and an independent-city county ID. A point can match both. A reach query selecting places emits only its place ID.

The paths below use a dedicated US endpoint. On a shared hostname, prefix US API and documentation requests with `/us`. Display descriptors already include this prefix in their geometry paths. [Shared-host routing](US_DEPLOYMENT.md#serve-canada-and-the-us-on-one-hostname)

On the local US endpoint, authenticated `GET /v1/datasets/current/summary` advertises `country=US`, `dataset_version`, the Census vintage and US contract revision, supported operations and their revisions, and the jurisdictions covered per level. For this pilot the layer is `census` and all three levels have state FIPS coverage `["11","24","51"]`. Both releases advertise `point_lookup: 1` and `place_circle: 1`. The display-enabled release also advertises `place_display_package: 1` and the roster in `display_group.place_ids`. Consumers pin subsequent reads using the US dataset version and key their results by provider and operation revision. The selected version is the SHA-256 of the US release manifest.

## Point and reach semantics

- **Point lookup.** Submit WGS84 longitude and latitude to `POST /v1/lookup`. Return all matching state, county and place IDs grouped by level, using full assignment polygons including their boundaries. Multiple same-level matches on a shared edge are explicit and sorted by ID. A point inside the footprint with no place returns its state and county and an empty place list. Outside the footprint, or where a missing or disputed polygon could change the answer, return 409 `coverage_incomplete`. If an issue lacks a trustworthy affected extent, use the entire affected jurisdiction as the uncertainty bound.
- **Advertising reach.** Submit a closed WGS84 geodesic circle to `POST /v1/lookup/circle`, with `layer=census`, `level=place` and an integer radius from 1,000 through 100,000 metres. Include every incorporated place and CDP whose filled assignment polygon intersects the circle, including edge contact. Preserve holes. The result describes named-place reach. Consumers needing an exhaustive county partition must select a separately supported county operation. Unsupported combinations return 422.
- **Completeness before pagination.** Require proof that the whole circle is within the published footprint and all relevant place assignments are known. A failed coverage proof returns 409 `coverage_incomplete` with no result page. A fully covered circle may match zero places. An infrastructure or integrity failure is a service error. Sorted stable place IDs occur once across all pages. Return total and next offset, null on the final page. Use the existing circle page bounds and dataset-pin rules, with a US-specific calculation revision starting at 1. A stale dataset or calculation pin returns 412. [Maps pagination conventions](CIRCLE_API.md)

### Worked examples for the 2026 pilot

Coordinates below are public example inputs in longitude, latitude order. The offline acceptance command checks these results against full source polygons.

| Point or circle | Expected result |
|---|---|
| Alexandria, VA at −77.05, 38.80 | State `us-state-51`, independent city `us-county-51510`, incorporated place `us-place-5101000`. |
| Washington, DC at −77.04, 38.90 | District `us-state-11`, county equivalent `us-county-11001`, place `us-place-1150000`. |
| Waldorf, MD at −76.90, 38.63 | State `us-state-24`, Charles County `us-county-24017`, CDP `us-place-2481175`. |
| Rural Charles County at −76.87, 38.56 | The same state and county as Waldorf, with an empty place list. |
| Farmville, VA at −78.38815, 37.31230 and −78.39282, 37.29768 | Both return `us-place-5127440` and `us-state-51`. The first point is in Cumberland County (`us-county-51049`), the second in Prince Edward County (`us-county-51147`). A county membership search finds Farmville through either. |
| 80 km from Hughesville, MD at −76.76, 38.55 | Coverage succeeds across MD, VA and DC. The conservative envelope fits inside the pilot footprint. Alexandria and Washington both have interior points within 80 km. The authenticated API returned 400 distinct places across eight pages of 50, matching the independently verified set. |
| 80 km from Carroll County, MD at −77.30, 39.62 | 409 `coverage_incomplete`. The circle reaches Pennsylvania. The point at −77.30, 39.80 lies outside the pilot and inside the radius. |

## Run the local API

Install the repository dependencies and build or reuse the [verified pilot directory](US_PILOT_DATASET.md). Set `US_MAPS_API_TOKENS` to a JSON object mapping local consumer names to distinct bearer tokens of 32–256 URL-safe characters. The following example generates an ephemeral credential in the shell environment. Supply the US version from the verified dataset handoff when launching the process.

```sh
export US_MAPS_API_TOKENS="$(.venv/bin/python -c 'import json,secrets; print(json.dumps({"local": secrets.token_urlsafe(32)}))')"
.venv/bin/python -m us_maps.api .local/us-pilot/release \
  --version 5289c30eeaf1494d742719397003ec23879ec53bd5102653c72d919a0a2fdab3
```

The command listens on `127.0.0.1:8011` and accepts `--port`. Startup verifies the release pin and source lock and constructs in-memory indexes. Startup failure prevents serving. `/docs` and `/openapi.json` describe the routes. Send the configured bearer token in the Authorization header for every `/v1/` request. The API sends `Cache-Control: no-store`, includes the loaded version in `X-Maps-Dataset-Version` on authorized responses, and disables access logging. The token map and release path are specific to this process.

A successful point response has `dataset_version`, `representation_revision` and `matches` containing `state`, `county` and `place` arrays. For reach, start with this JSON body. Send `If-Circle-Revision: 1` to pin the calculation.

```json
{"longitude":-76.76,"latitude":38.55,"radius_m":80000,"level":"place","layer":"census","limit":50,"offset":0}
```

Each successful circle page includes the version, revision, query, `coverage_complete: true`, offset, limit, total, next offset and an array of `{id, level}` items. Send the returned `next_offset` and quoted dataset version in `If-Match` on every continuation. An offset equal to the total returns an empty final page. A larger offset returns 422. Missing continuation pins return 428. Both geography operations return 409 for incomplete coverage, with a reason and no result items. The reasons are `outside_pilot_coverage` (containment could not be established) and `uncertain_place_geometry` (one or more affected states have unlocated missing or disputed place geometry). Authentication failures return 401, invalid inputs 422, rate limits 429, and exhausted computation budgets or service failures 503.

Containment uses the dissolved state footprint including holes. If the enclosing rectangle crosses the footprint boundary, the service checks the actual circle against each ring of the component containing its center. Reach uses the shared WGS84 distance predicate with coordinate-linear edges and its 10 mm numerical band. A boundary touch within that band can conservatively return 409 when whole-circle containment cannot be proved. All pages use full assignment polygons, two concurrent circle slots and the shared time and geometry budgets. [Circle distance conventions](CIRCLE_API.md)

## Reproduce the real HTTP acceptance check

```sh
.venv/bin/python -m us_maps.acceptance .local/us-pilot/release
.venv/bin/python -m unittest tests.test_us_lookup tests.test_us_pilot tests.test_circle -q
```

The offline checker starts an authenticated in-process HTTP service. It independently considers every place polygon, tests center containment and samples every ring at successively finer spacing. A WGS84 arc-length bound between samples proves exclusion. It then checks the sorted IDs and pagination metadata against every API page. For the pilot version above, the eight pages contained 400 IDs. The SHA-256 of the UTF-8 IDs in sorted order with a newline after each was `5dba3e674139620d8d0810e11724698e2478a5d38462adf132d875acef0fee72`. The Carroll County request returned 409 before the first page. The existing Canadian release pinned in `dataset.lock.json` also passed local readiness, summary, point lookup and calculation-revision-2 circle requests on December 3, 2026.

## First shared map

Use one curated five-place group, `us-display-dc-core`, for initial display. The selection rule is the following fixed roster of DC and four nearby pilot communities. Every member's containing county has the Census core-based statistical area code 47900 in the pinned county file. This roster bounds the first map and makes no claim to cover the entire metropolitan area. [Source inventory](../us_maps/tiger2026.json)

| Place | Selection ID | County establishing CBSA 47900 membership |
|---|---|---|
| Washington, DC | `us-place-1150000` | District of Columbia, `11001` |
| Alexandria, VA | `us-place-5101000` | Alexandria independent city, `51510` |
| Arlington CDP, VA | `us-place-5103000` | Arlington County, `51013` |
| Bethesda CDP, MD | `us-place-2407125` | Montgomery County, `24031` |
| Silver Spring CDP, MD | `us-place-2472450` | Montgomery County, `24031` |

### Opening a selection

1. Read `GET /v1/datasets/current/summary` with the server-held US bearer token. Discover the display capability, member IDs and current US dataset version.
2. Request `GET /v1/areas/{place_id}/display-package?layer=census` with the quoted US version in `If-Match`. The layer defaults to `census`. The descriptor (`us-place-display-package.v1`, revision 1) supplies the requested ID, its `viewport_bbox`, the group extent, member IDs, actual browsing parents, county affiliations, source attribution and geometry reference. Bounds use west, south, east, north order.
3. Reuse locally verified bytes for `geometry.sha256`, or request the returned origin-relative `geometry.path` once, with the same token and dataset pin. Identity and gzip serve the existing `area-display-geometry.v1` FeatureCollection. Hash the **decoded** bytes. Retain the attribution with the artifact.
4. Draw the group and fit the requested place's `viewport_bbox`. Switching from Washington to Alexandria only requires a new descriptor. For example, Washington's bounds are `[-77.119759, 38.791645, -76.909393, 38.995845]` and Alexandria's are `[-77.144359, 38.785216, -77.037288, 38.844923]`.

Both routes support GET, HEAD and authenticated conditional reads. `If-Match` pins the dataset before `If-None-Match` can return 304. The two transfer encodings have distinct strong ETags. Responses are private/no-store and artifact responses vary on Authorization and Accept-Encoding. A missing package for a known place returns 409, unknown areas and hashes return 404, unsupported roots, layers, parameters and byte ranges return 422, and unacceptable encodings return 406. A file that fails its serving check returns 503. Lookup-only releases advertise only their lookup capabilities.

The offline builder checks county CBSA codes, projects the five polygons to NAD83 / UTM zone 18N, simplifies their shared coverage at a 15 m tolerance, and rounds geographic coordinates to six decimal places. It checks topology, polygon components and hole counts. The five shapes use 1,484 display vertices, including ring closures, from 17,425 source vertices. Point and circle queries continue using the full assignment catalogue.

### Local acceptance on December 4, 2026

The five descriptors are 2,162–2,163 bytes. Each references the same 34,756-byte canonical artifact (9,177 bytes gzip), SHA-256 `21b158ae06808ce83f27774a496eb045005fab930e5409217e85c648dadfffa4`. The synthetic release-update test changes a place name and verifies a new dataset pin and descriptor ETag while both geometry encodings stay byte-identical.

```sh
.venv/bin/python -m us_maps.check_display .local/us-pilot/release-display \
  --version dc61ebe0d4e18077c314dc59e4a45b9084a2cd41b93111e4490ac666adae804f --samples 10
.venv/bin/python -m us_maps.acceptance .local/us-pilot/release-display
```

Ten trials rotated the selected place across fresh app instances. Each request opened a new loopback TCP connection. Cold values cover the first descriptor and first gzip request after startup verification, with advisory page-cache eviction for the gzip file. Warm values cover the next request for each representation. Measurements used Python 3.14.7 on x86-64 Linux, Intel Core i5-3210M, with the repository regression suite also running. The measured interval begins at the HTTP request and ends at the indicated byte. Network transit beyond loopback, startup, basemap loading and browser rendering require separate measurements.

| Representation | Median first byte | p95 first byte | Median complete | p95 complete |
|---|---:|---:|---:|---:|
| Cold descriptor | 10.9 ms | 108.2 ms | 10.9 ms | 108.3 ms |
| Warm descriptor | 13.7 ms | 16.7 ms | 13.7 ms | 16.7 ms |
| Cold gzip artifact | 22.0 ms | 63.4 ms | 22.0 ms | 63.5 ms |
| Warm gzip artifact | 15.6 ms | 48.9 ms | 15.6 ms | 49.0 ms |
