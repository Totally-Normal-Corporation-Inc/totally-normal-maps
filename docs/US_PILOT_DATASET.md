# Build and verify the US pilot dataset

The offline builder reads the 2026 Census TIGER/Line state, county and place shapefiles. National state and county archives are filtered to state FIPS 11, 24 and 51. Each of the three place archives is read in full. The Census Bureau gives January 1, 2026 as the legal boundary reference date and October 14, 2026 as the release date. The source lock records the five official URLs, locally measured byte lengths and SHA-256 checksums, CRS, attribution and reviewed jurisdiction counts. [Census release](https://www.census.gov/geographies/mapping-files/2026/geo/tiger-line-file.html) · [Source lock](../us_maps/tiger2026.json)

## Reproduce from the checkout

Use the repository Python environment with its pinned spatial dependencies. For first acquisition, download the five ZIPs once into an ignored source directory. The build, tests and acceptance commands thereafter work offline.

```sh
mkdir -p .local/us-pilot/tiger2026
(
  set -eu
  cd .local/us-pilot/tiger2026
  base=https://www2.census.gov/geo/tiger/TIGER2026
  for source in STATE/tl_2026_us_state COUNTY/tl_2026_us_county \
                PLACE/tl_2026_11_place PLACE/tl_2026_24_place PLACE/tl_2026_51_place
  do
    curl -fLSs --retry 2 "$base/$source.zip" -o "${source##*/}.zip"
  done
)
.venv/bin/python -m us_maps.pilot build .local/us-pilot/tiger2026 .local/us-pilot/release
.venv/bin/python -m us_maps.pilot verify .local/us-pilot/release
.venv/bin/python -m us_maps.acceptance .local/us-pilot/release
.venv/bin/python -m unittest tests.test_us_pilot -v
```

Choose a fresh output directory for every build. The builder checks the source pins before parsing the shapefiles. It stages a complete release, verifies it, and renames it into place. An existing release remains usable after a failed build. The lookup-only base release contains four files.

| File | Contents |
|---|---|
| `catalogue.sqlite3` | Per-area native full-resolution WKB, source identifiers and class, type and functional status, state browsing parent and indexed place/county relationships. |
| `inventory.json` | Per-jurisdiction counts by type, relationship counts and all known assignment gaps with reasons. |
| `sources.json` | Copy of the reviewed source lock, including attribution. Keep it with the data. |
| `manifest.json` | Format revision and exact SHA-256 and byte count of the other three files. Its own SHA-256 is the dataset version. |

Pin a trusted build using `verify DIRECTORY --version VERSION`. Verification checks the release file allowlist, all payload hashes, the source lock, SQLite integrity and foreign keys, and reconciles jurisdiction, relationship and qualification counts with the inventory. Without an external pin the verifier checks internal consistency. Rebuild into a second directory and compare both reported versions and files with `diff -qr FIRST SECOND`. This checkout-based pilot has one reviewed source vintage. The US deployment lock pins the display-enabled release and its lookup-only predecessor. [Image build and rollback procedure](US_DEPLOYMENT.md)

## Prepare the display-enabled release

Run the second offline build against the pinned base. Use a fresh output directory. Both commands below use the versions produced locally from the 2026 inputs.

```sh
.venv/bin/python -m us_maps.pilot prepare-display .local/us-pilot/release .local/us-pilot/release-display \
  --version 5289c30eeaf1494d742719397003ec23879ec53bd5102653c72d919a0a2fdab3
.venv/bin/python -m us_maps.pilot verify .local/us-pilot/release-display \
  --version dc61ebe0d4e18077c314dc59e4a45b9084a2cd41b93111e4490ac666adae804f
```

The new manifest format `us-pilot-release.v2` binds the original SQLite catalogue, inventory and source lock plus `dc-core.json` (base descriptor), `dc-core.geojson` (canonical geometry) and `dc-core.geojson.gz` (reproducible wire encoding). Two independent preparations produced byte-identical releases. The offline verifier reproduces the three display files from the source catalogue and compares their bytes. A missing or disputed group member, a missing county affiliation, or a failed geometry or integrity check prevents the new directory from being published.

To run the display-enabled API, use the same US bearer token configuration, pass the new release directory to `us_maps.api` and pin its own version. Startup checks the sealed file inventory and hashes, decoded gzip contents, feature IDs, counts, bounds, membership and attribution, and caches five small response descriptors. Both delivery encodings remain file-backed. A lookup-only v1 release can still be opened using its original pin. [HTTP contract and timings](US_PILOT_CONTRACT.md#first-shared-map)

## Geometry and county membership

Assignment WKB retains the full TIGER polygons in native NAD83, longitude first (EPSG:4269). Rings, holes and islands are preserved. In this footprint the WGS84 examples use EPSG operation 1188, NAD83 to WGS 84 (1), which has identical numeric longitude/latitude and stated 4 m transformation accuracy. The native CRS travels with the inventory. Survey or property decisions need other evidence. [Census usage and citation guidance](https://www2.census.gov/geo/pdfs/maps-data/data/tiger/tgrshp2026/TGRSHP2026_TechDoc_Ch1.pdf)

The builder checks that county polygons within each jurisdiction form a valid coverage and their union equals the state polygon. A place's memberships require positive-area intersection in the same state. The union of its member counties must cover its entire polygon. C7 independent-city place and county records, and Washington's C5 place and DC county equivalent, must each describe equal territory before the role link is accepted. Sources keep separate IDs even when their boundaries coincide. A touching-only neighbor contributes no membership.

An unexpected invalid or missing polygon aborts the build. A reviewed place geometry issue must match its source condition, or be explicitly recorded as `boundary_disagreement`. That place stays in the inventory, carries an unavailable reason and has no assignment WKB or derived county links. Incomplete state or county footprints block this pilot build. The release below has zero recorded geometry issues. This assesses the pinned Census data for the pilot use case. [US lookup and reach contract](US_PILOT_CONTRACT.md)

## Local acceptance on December 3, 2026

| Jurisdiction | States or districts | Counties | Independent-city county equivalents | Other county equivalents | Incorporated places | CDPs |
|---|---:|---:|---:|---:|---:|---:|
| District of Columbia | 1 | 0 | 0 | 1 | 1 | 0 |
| Maryland | 1 | 23 | 1 | 0 | 157 | 379 |
| Virginia | 1 | 95 | 38 | 0 | 227 | 473 |
| **Total** | **3** | **118** | **39** | **1** | **385** | **852** |

The release contains 1,398 areas, 1,267 place/county relationships, 30 multi-county places and 40 equivalent-role pairs. Every area has full assignment geometry. The acceptance command checks six point inputs including the two sides of Farmville, county membership, CBSA evidence for all five display selections and footprint witnesses for both 80 km circles. The same command now also checks real HTTP point results, reaches every Hughesville page and verifies the out-of-coverage response. [Milestone 3 acceptance](US_PILOT_CONTRACT.md#reproduce-the-real-http-acceptance-check)

Two local builds produced the following manifest SHA-256.

```text
5289c30eeaf1494d742719397003ec23879ec53bd5102653c72d919a0a2fdab3
```

The SQLite catalogue is 24,096,768 bytes. With the source archives already on local disk, two successive builds took 10.05 s and 11.72 s. The Python process peaked at 186,032 KiB RSS across both builds. Reproduction environment was x86-64 Linux, Python 3.14.7, SQLite 3.53.4, GDAL 3.12.4, GEOS 3.13.1, Shapely 2.1.2, pyogrio 0.13.0 and pyproj 3.7.2. SQLite serialization can vary by toolchain. Treat another digest as a different artifact and verify its inventory before pinning it.
