# US pilot geography contract

Revision 1 covers the District of Columbia, Maryland and Virginia. The local read-only API serves the verified dataset through the summary, point lookup and circle routes below. The display group is scheduled for milestone 4. [Roadmap](US_MAPS_ROADMAP.md) · [Build and inventory](US_PILOT_DATASET.md)

## What a consumer can select

A US area ID is `us-<level>-<GEOID>` with leading zeros preserved. The three levels are `state` (two digits), `county` (five) and `place` (seven). The state layer includes DC. The county layer includes independent cities and the DC county equivalent. A place is either an incorporated place or a census-designated place (CDP). The latter is a named statistical community. Each ID carries its source GEOID, fully qualified GEOID, geography type, and the dataset's boundary vintage. Retain the ID across name or shape updates when the Census identity continues. Review changed, retired or reassigned codes at each vintage change and record successors explicitly. [Census identifiers](https://www.census.gov/programs-surveys/geography/guidance/geo-identifiers.html) · [Census-designated places](https://www.census.gov/programs-surveys/bas/information/cdp.html)

States are the browsing parents of both counties and places. A separate relationship makes a place discoverable from every county with which it shares positive area. A line or point of contact contributes no membership. Arlington CDP and Arlington County have separate roles. Alexandria has a place ID and an independent-city county ID. A point can match both. A reach query selecting places emits only its place ID.

On the local US endpoint, authenticated `GET /v1/datasets/current/summary` advertises `country=US`, `dataset_version`, the Census vintage and US contract revision, supported operations and their revisions, and the jurisdictions covered per level. For this pilot the layer is `census` and all three levels have state FIPS coverage `["11","24","51"]`. The current operations are `point_lookup: 1` and `place_circle: 1`. Consumers pin subsequent reads using the US dataset version and key their results by provider and operation revision. The selected version is the SHA-256 of the US release manifest.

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

| Place | Selection ID |
|---|---|
| Washington, DC | `us-place-1150000` |
| Alexandria, VA | `us-place-5101000` |
| Arlington CDP, VA | `us-place-5103000` |
| Bethesda CDP, MD | `us-place-2407125` |
| Silver Spring CDP, MD | `us-place-2472450` |

Each selection resolves to the same prepared group geometry and uses the selected place's own display bounds for initial framing. A group is a display selection only. Changing it has no effect on administrative relationships or reach. Milestone 4 will publish actual byte sizes, geometry identity and focus bounds after building the display artifact.
