# Canadian walking and cycling directions

Build one national graph from the routable OpenStreetMap network, including the
ordinary streets that connect paths. Draw the filtered [outdoor display layer](OUTDOORS.md)
separately. A path ending at a junction can lead into a legal road segment and
back onto a path. Keep the road segment visible in directions. Never draw a
straight line across a gap or label a road as protected.

## Offline build

Use Python 3.14 in a separate environment. The normal geography service has
no Valhalla dependency. Use one dated [Canada extract](https://download.geofabrik.de/north-america/canada.html)
with an OSM replication timestamp and an independently reviewed SHA-256.
Retain the original and record its date, URL and digest. Prepare a matching
SpatiaLite time zone database following the
[Valhalla 3.9.3 recipe](https://github.com/valhalla/valhalla/blob/3.9.3/scripts/valhalla_build_timezones).
Keep the source version and the database digest. Use a fresh local directory
on a filesystem that supports hard links and atomic renames.

```sh
python3.14 -m venv .venv-routing
.venv-routing/bin/python -m pip install -r requirements.lock osmium==4.4.0 pyvalhalla==3.9.3
.venv-routing/bin/python -m totally_normal_maps.routing_build \
  --pbf "$PBF" --sha256 "$SOURCE_SHA256" --timezone "$TZ_DB" \
  --timezone-sha256 "$TZ_SHA256" --output "$RELEASES" --jobs 4
```

The build creates administrative polygons, routing tiles and an indexed tar,
then derives the companion layer from the same source. Elevation is omitted.
A bicycle trip in each province and territory and one Quebec–Ontario crossing
must all return geometry and plausible lengths. The last output line names the
candidate directory. The name is the SHA-256 of its exact manifest bytes.
A pin identifies a particular build. Rebuilding can change archive metadata
and produce a different pin even for the same inputs.

| File | Purpose |
| --- | --- |
| `manifest.json` | Schema, engine, source dates and hashes, both archive hashes and sizes, unpacked graph hash, display pin, counts, test trips and credit |
| `graph.tar.gz` | Private transport copy of the routing graph |
| `outdoors.tar.gz` | Display index, tiles, independent display manifest and offline destination candidates |

Reserve space for the PBF, node index, temporary tiles, tar and archives.
One July 2026 test used a 6.40 GB PBF, a 1.93 GB graph tar and about
806 MB for both compressed archives. The five-thread graph build reached
about 9.1 GiB sampled process memory. Allow extra RAM for the OS and
filesystem cache. Start with 32 GiB RAM and 50 GiB free scratch as planning
allowances. Record actual high-water marks for each new source.

## Inspect before adoption

Supply the expected pin separately from the files. Run each install in a
fresh directory. This example accepts only a local, trusted build. A checksum
alone cannot establish who built a native graph.

```sh
.venv-routing/bin/python - "$RELEASES" "$PIN" "$CHECK_DIR" <<'PY'
from pathlib import Path
import sys
from totally_normal_maps import routing
base, pin, dest = sys.argv[1:]
folder = Path(base) / pin
root = Path(dest)
root.mkdir(parents=True, exist_ok=False)
archive = root / "graph.tar"
info = routing.unpack_graph(folder, pin, archive)
print(routing.probe(routing.actor(archive)))
print(routing.unpack_display(folder, pin, root / "display"))
print(info["source_timestamp"], info["counts"])
PY
```

The routing tar remains intact on disk. The engine maps it and reads relevant
pages. A 128 MiB tile cache controls one part of memory use. Searches, heap,
native code and the kernel file cache also use memory. Stream decompression to
disk with headroom for both copies. Mount the verified tar read-only when
sharing it. Use the companion **display** pin printed in the path with
`MAPS_OUTDOOR_SHA256`. Only expose the approved paths in [OUTDOORS.md](OUTDOORS.md).
Keep the graph, candidate file and raw archives off public tile origins.

Check date and counts by region, diagnostic logs, new gaps, access rules,
actual entrances, seasonal closures, ferries, rural examples and ambiguous
place matches. Check both languages and both modes on the target OS and
architecture. The sample trips test connectivity. They cannot verify
unmapped paths, legal restrictions, trail safety, snow or live closures.

## Private HTTP interface

Use `routing_api.create_app(engine, pin, token)` only after verifying and probing
the tar. Run one process, disable access logs and body capture, and restrict
network access. A service credential of at least 32 ASCII characters stays
on the server. Keep coordinates out of URLs, logs, shared caches and queues.

* `GET /readyz` returns readiness and the loaded pin.
* `POST /route` accepts one destination up to 150 km away in a straight line.
  The result contains Valhalla trip legs, encoded shape, maneuvers and summary.
* `POST /matrix` accepts one to five destinations within 40 km and returns
  `sources_to_targets` times in seconds and distances in kilometres.
  Both endpoints accept optional `depart_at` in `YYYY-MM-DDTHH:mm` format,
  in the origin's local time. Omit it for departure now. A matrix uses the
  same requested departure for every destination, preserving the input order.
  Handle unreachable entries even when other destinations have routes.

Send `Authorization: Bearer <service token>` and `Content-Type: application/json`.
For example, request French directions from Gatineau to Ottawa.

```json
{
  "origin": {"lat": 45.4190325, "lon": -75.7494534},
  "destinations": [{"lat": 45.42333, "lon": -75.696695}],
  "mode": "bicycle",
  "preference": "paths",
  "language": "fr",
  "depart_at": "2027-07-10T10:00"
}
```

Coordinates are decimal WGS84 within a coarse Canadian bounding box. The box
does not establish jurisdiction. Modes are `bicycle` and `pedestrian`.
Cycling defaults to `paths`. The `direct` preference increases willingness to
use roads. Both can use shared roads. Language defaults to `en`. A route
uses current time or the given origin-local date and minute. Verify seasonal
assumptions independently. A success includes `version`, `attribution` and
`result`. Preserve [© OpenStreetMap contributors](https://www.openstreetmap.org/copyright)
and the ODbL notice. Record [time zone data](https://github.com/evansiroky/timezone-boundary-builder)
and engine versions with each build.

Bodies are limited to 4 KiB. Invalid requests return 400, 401, 413 or 422.
One calculation runs at a time and one can wait. Busy responses return 503
with a retry hint. A timeout returns 504 after eight seconds. A running
native search can outlive the HTTP request and retains its slot. Keep map
browsing independent when a calculation fails.

## Offline tests

Run `python -m unittest tests.test_routing tests.test_outdoors` with test
dependencies. These tests require no download, cloud account or real PBF.
Run the explicit local acceptance above for a national release.

## Outside clients

The internal matrix still returns one row in input order. Each cell uses a
route summary for the requested departure, without maneuvers or edge tracing. In this
build the native time-distance matrix returned a bicycle ride for Westboro
Beach when the current-departure route failed. A July departure succeeded.
Never silently substitute a different departure. A missing trip has null
time and distance. Overload and deadlines fail the entire request.

The one-worker pool runs at most five summaries serially under a 2.4 s deadline
including queue time. After expiry a running native search holds its slot
until it exits. Further destinations are skipped. On the local one-CPU test,
five cycling summaries took roughly 0.5–1.1 s for a sample containing an
unreachable ride, versus 28–90 ms for the bulk algorithm. Repeat load tests
under realistic traffic before sizing production.

For one bicycle route, `result.streets` reports contiguous on-road edge uses
as inclusive `begin` and `end` shape indices and approximate `metres`.
`null` means no trustworthy match. The fallback requires the exact same
encoded shape. A painted bike lane can count as street travel. These sections
offer context and do not establish safety, public access or live conditions.
Walking returns no street analysis.
