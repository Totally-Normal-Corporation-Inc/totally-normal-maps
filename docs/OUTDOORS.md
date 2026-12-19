# Canadian outdoor display layer

The optional layer draws cycling and walking or hiking segments. It uses an
independent release so replacing a trail cannot change an administrative
assignment, a boundary package or a circle calculation. The Canada server can
serve the files directly. No separate process is needed for tile requests.

## Build a candidate

For a matching routing graph and outdoor display release, follow the
[national routing build](ROUTING.md). The following workflow builds the display layer alone.

Install the [outdoors] extra only in the builder environment. Supply an
independently reviewed source SHA-256 and a new local archive filename.
The explicit download reads [Geofabrik Canada](https://download.geofabrik.de/north-america/canada.html)
with 16 GiB and four-hour limits. The publisher's latest file can change.
A checksum mismatch aborts before parsing. A dated, retained file is preferred for replay.

```sh
.venv/bin/python -m pip install -e '.[outdoors]'
.venv/bin/python -m totally_normal_maps.outdoors \
  --download "$ARCHIVE/canada-$DATE.osm.pbf" --sha256 "$SOURCE_SHA256" --output "$RELEASES"
```

For an existing PBF use `--pbf "$FILE"` in place of `--download`.
Keep the original file and its digest. The builder needs local temporary space
for an on-disk node index and an intermediate SQLite database. The optional
`--prepared "$DB"` path accepts only a trusted local SQLite snapshot with the
same objects, sources and spatial index. No HTTP endpoint accepts input files.

The printed version is the SHA-256 of the manifest. Each completed build
appears atomically in a new `$RELEASES/$VERSION` directory. Retrying an
already present target refuses to overwrite it. The manifest includes source
timestamps, input hashes, skipped geometries, counts, index and candidate
digests and credit. Compare counts, dates, skips and representative tiles
against the preceding release before adoption. Keep a prior verified release
available for rollback. A build never changes serving configuration.

## Serve the release

Supply both settings to the existing Canada server. Keep the files on a
read-only filesystem outside the public web root.

```sh
MAPS_OUTDOOR_RELEASE="$RELEASES/$VERSION" MAPS_OUTDOOR_SHA256="$VERSION" \
  .venv/bin/maps api --dataset "$GEOGRAPHY_RELEASE"
```

The server checks the pin, index, sizes and decoded tile hashes on startup.
The compressed file digest is checked again on reads. A bad optional release
returns 503 for outdoor reads while administrative lookups remain available.
A missing configuration, unknown version or unindexed tile returns 404.
Use the current pointer to verify the new process before directing traffic.
The process serves one outdoor version. Retain old paths at the CDN or keep
the prior origin reachable during a rollout. Revert both settings together
to roll back. Schedule preparation separately from promotion.

## Public GET and HEAD routes

| Path | Response |
| --- | --- |
| `/outdoors/ca/current.json` | Revalidated JSON with `version` |
| `/outdoors/ca/{version}/manifest.json` | Exact `outdoors.ca.v1` manifest |
| `/outdoors/ca/{version}/index.json` | Sorted nonempty cells, each `[x,y,cycling_count,trails_count,decoded_tile_sha256]` |
| `/outdoors/ca/{version}/tiles/{z}/{x}/{y}.geojson` | Clipped GeoJSON FeatureCollection, gzip or identity |

These display routes need no bearer key and accept no query parameters. Use
only the outdoor version in their paths. The normal service-wide
`X-Maps-Dataset-Version` refers to administrative geography. Responses support
ETags and 304. Versioned paths have a one-year immutable cache policy.
Configure the existing CORS allowlist for browser origins.

Use XYZ Web Mercator tile coordinates at the manifest zoom (12). At wide
zoom aggregate the index, then request only visible nonempty cells at detail
zoom. Counts include a way in each cell it crosses. Absence means no qualifying
segment in this snapshot. Handle a failed indexed tile as unavailable.
Coordinates in GeoJSON are WGS84 longitude then latitude. A tile is at most
2 MiB decoded. Each feature has an OSM way ID, a LineString or MultiLineString,
`properties.layer` (cycling or trails), `kind`, `name`, nullable `hiking_route`
and available selected OSM tags. Preserve pieces across tiles, even when IDs
repeat. Use IDs to group a selection. Display lines cannot establish access,
connectivity, routing or current conditions.

## Explorer

The Canadian explorer can draw either layer or both. It reads only the
same-origin public display routes, with no API key or candidate feed. Use
HTTPS or loopback for browser digest verification. The display-only
`maps serve` preview has no outdoor service. Use a combined deployment with
the settings above for a real release.

At map zoom 10 or higher the browser verifies the manifest and index, then
fetches matching visible nonempty cells in groups of up to four concurrent
requests. If a viewport needs over 36 cells, zoom in to narrow it. The browser
checks the decoded bytes before drawing each tile. **Retry paths** rereads
the version pointer, including after a release change. Uncheck both controls
to clear the layer and its in-memory data. Map links retain layer choices.

## Candidate handoff and coverage

The separate `candidates.ndjson` file is for offline import. Each line contains
`source_id` (node/ID or way/ID), `kind`, `name`, optional translations in
`names`, `lat` and `lon`. It is never served under the display paths. Use the
manifest hash and `candidates_sha256` to check the handoff. Consumers decide
which matches to publish. Keep their identifiers and decisions outside Maps.

Lines include cycleways, designated shared paths, direct hiking route members,
graded hiking ways and qualifying named paths with walking tags. One primary
layer is chosen per way, with cycling first. Road lanes are excluded. Common
private, restricted, motorized and informal ways are excluded. Coverage varies.
Points include named parks, beaches, viewpoints, campsites, trailheads, rentals
and bike stations. A point on a way is a representative location. It does
not identify an entrance. Multipolygon relations and live availability are
outside this version.

Keep [© OpenStreetMap contributors](https://www.openstreetmap.org/copyright)
visible and linked. Preserve ODbL notices, source provenance and applicable
data or change-set access when distributing the derived data. Publish only
approved display paths through shared HTTP caches.

## Focused checks

```sh
.venv/bin/python -m unittest tests.test_outdoors tests.test_cover_api tests.test_api -q
```

The optional parser test builds its own miniature PBF. The download test uses
an in-memory response. Real Canada data is an explicit separate acceptance run.

### Local clients

To serve a verified folder in isolation use
`python -m totally_normal_maps.outdoor_local DISPLAY_DIR DISPLAY_PIN --origin http://localhost:3000`.
This listens on loopback port 8092. Only registered GET and HEAD routes can
serve release data. The candidate file stays private. Never serve the whole
directory with a static file server. For the normal Maps server configure
`MAPS_CORS_ORIGINS` for the website. Clients fetch and verify the index and
visible tiles without credentials.
