# Security model

## Public source and private operations

This repository contains no live deployment credentials or consumer database
records. Keep company-specific infrastructure, operator runbooks and production
configuration in private infrastructure automation. Keep credentials in a secrets
manager, including for private deployments. Public source is not permission to use
a hosted API. Source and data licences are documented separately in NOTICE.md.

If reporting a suspected credential exposure or exploitable vulnerability, contact
a maintainer privately using their repository profile or GitHub private vulnerability
reporting if enabled. Do not include secrets or exploit details in a public issue.
Rotate/revoke an exposed credential; deleting a Git commit is insufficient.

## Serving boundary

- The API loads a checksummed immutable release and has no mutation endpoints.
- Production mode requires an independently pinned manifest and at least one API
  key. Every geography request must authenticate; anonymous hosting is unsupported.
  Only loopback development without configured keys permits anonymous API requests.
- Public map browsing uses separate display files without API credentials. Keep
  keys out of browser JavaScript, public assets, URLs and request logs.
- Combined deployments serve only checksummed, allowlisted display assets under
  versioned `/maps/` URLs. Website responses permit public immutable caching;
  protected API responses remain `no-store` except the five bounded reference GETs
  under `/v1/datasets/current/`. Those use `private, no-cache` and `Vary: Authorization`:
  authentication, rate limits and the dataset precondition run before every 304.
  Shared caches must not store them. Private reference storage must retain version,
  scope and credential isolation. Coordinate lookup bodies are never cached.
  The raw database is never a static asset.
- Use TLS at the gateway. Tokens are independent per consumer and compared without
  ordinary string timing comparisons. The service never requires cloud write access
  or consumer database credentials.
- No arbitrary URLs, SQL, uploaded geometry or filesystem paths are accepted in
  API requests. Bound request bodies, batches, pages, query strings, response sizes
  and server concurrency. Rate limits are per client/process, not a distributed quota.
- Circle discovery accepts a point and bounded radius, uses full immutable
  geometry, and caches no coordinate results. It permits two computations per
  process, with cooperative time/vertex/distance budgets and 128 KiB responses.
  Budget exhaustion returns 503; uncertain coverage returns 409, never a successful
  partial result. Continuations require a dataset precondition; clients can also
  pin the calculation revision. See [the circle contract](docs/CIRCLE_API.md).
- Proxy headers are disabled. Authentication never trusts X-Forwarded-For. Configure
  gateway-level rate limits across replicas rather than enabling spoofable IP headers.
- Minimal health checks intentionally allow load-balancer IP Host headers. Geography
  routes use an explicit host allowlist. CORS is disabled unless explicitly configured.
- Uvicorn access logs are disabled to avoid coordinates in URL logs. Validation errors
  omit submitted values. Unexpected errors return generic responses and log tracebacks
  once. Apply equivalent privacy controls to external proxies and log collectors.
- The old-style map preview remains loopback-only and serves a fixed asset allowlist.
  It is not a public administrative surface or a production authentication layer.
- The optional online background sends image requests (including the visible map
  extent and visitor IP) directly to `maps.geogratis.gc.ca` and
  `geoappext.nrcan.gc.ca`. CSP allows only those additional image hosts; scripts and
  fetch connections remain same-origin. Referrers are suppressed. API keys and
  assignment data are never sent to the providers. `?background=none` starts with
  no provider requests; selecting None removes the online layers.

## Outdoor files

The optional public `/outdoors/ca/` paths serve only version metadata, the
verified index and allowlisted tiles. Operators supply a trusted manifest pin
independently of administrative data. Never expose the containing directory,
the offline candidate feed, original extracts or intermediate SQLite files.
Keep deployment credentials and consumer associations out of the release.

## Data trust and integrity

Only operators choose source manifests and S3 locations. Verify source provenance
and licensing; source bytes are pinned before parsing. Geometry parsers still process
complex external files: run preparation jobs with resource limits and separate
permissions from serving tasks. Read-only serving tasks cannot publish releases.

S3 downloads require a trusted manifest hash, safe filenames, file/total byte budgets
and per-file hashes. They stage complete data before an atomic local publish. There
are no HTTP-triggered S3 fetches. SQLite uses read-only/query-only access and untrusted
schema execution is disabled. Canadian assignment queries operate on in-memory
indexes. The national US release keeps a sealed SQLite spatial index and reads
candidate full polygons through immutable, query-only connections. The release
verifier checks the index envelopes against those polygons before pinning.
Each national worker checks the catalogue's file identity when opening a query
and again before returning results. Replacing the catalogue requires a worker
reload against the new pin.

Population preparation is an offline operator action: pinned source files and a
complete territory-bound crosswalk produce a new immutable release atomically.
Counts and provenance are validated at startup; stale geographic bindings fail
closed. Ordinary catalogue reads use stored metadata and never fetch population
sources. No population write endpoint, browser key or shared response cache is
introduced. See [the population workflow](docs/POPULATION.md).

Combined builds fetch only the GitHub Release attachment named in the committed
dataset lock, over HTTPS. The exact ZIP size, ZIP hash and independent inner
manifest hash are required. Extraction rejects unexpected members, duplicates,
traversal, links and oversized expansion; files are verified before an atomic local
publish. Attribution travels with the distribution. The bundle seals code, website,
dataset and lock identities; startup verifies them before readiness. These hashes
depend on trusting the reviewed code/image and lock, not on trusting download metadata.
No GitHub credentials or runtime download are required. Keep the container root
filesystem read-only and deploy/roll back the complete image by immutable digest.

Hashes verify bytes, not geographical correctness. Missing coverage, invalid polygons,
candidate repairs, partial subdivisions and differing source vintages remain visible.
Do not promote an experimental dataset merely because its API or geometry tests pass.

## Contribution and release automation

Public CI uses hosted disposable runners with read-only repository permissions and
no AWS access. Workflow dependencies are pinned to commit hashes. Do not execute
untrusted pull-request code with `pull_request_target`, privileged `workflow_run`
jobs, production credentials or a runner on a private/home network. Treat public
issue/PR text as untrusted input to AI agents as well.

The separate manually dispatched application-release workflow runs only on `main`.
Its verification job has read-only permissions; only the final metadata-publication
job receives `contents: write`. It creates a new `app-*` GitHub Release after a
combined-image smoke test, without publishing an image or changing infrastructure.
Dataset publication requires an explicit local `--publish` command and uses
separate `dataset-*` prerelease tags. Never replace an existing tag or attachment;
enable GitHub immutable releases for server-side enforcement.

`./package.sh` is an explicit publication command: it invokes that publisher,
verifies the public download and creates a one-file deployment-lock PR. It requires
clean, synchronized main and passing CI, preserves the source redistribution
guard, and merges only through ordinary repository permissions and protections.
Its `--check` mode is offline and performs no GitHub writes. The script selects
data by the reviewed `dataset.source.json` pin, never by local modification time.

Production promotion belongs to a separate private workflow. Use short-lived cloud
authentication restricted to its repository and environment. Pin the reviewed image
digest and dataset manifest digest. A public contributor cannot deploy by changing
a branch, tag, package version or release title.

Before publishing, inspect the exact Git file list, scan it for secrets and review
build artifacts. `.gitignore` does not remove a file already tracked. `.dockerignore`
uses an allowlist so local datasets and credentials cannot enter the build context.
Publication scans are useful safeguards, not a complete security audit.

Use `tools/check_publication.py --staged` and `tools/check_secrets.py --staged` before
committing; a clean working copy does not prove that the staged bytes are clean.
Both scanners read the exact index, including ignored files explicitly staged.
The secret scanner works offline in a private temporary snapshot and never prints
credential values. Keep scanners current and review findings rather than broadly
excluding source files. Source-checksum exceptions cover named checksum
fields in the explicitly allowlisted geographic manifests, including reviewed
parent-catalogue/report digests in jurisdiction plans. These exceptions do not
approve changes to geographic evidence or exclude whole files from scanning.
The dataset lock exception is limited to its two exact checksum fields.
The `BOROUGH_SHA256` constant in `boundary_review.py` is accepted only when its
exact assignment matches the Montréal borough/district checksum in the municipal
source manifest from the same scanned snapshot. Other constants and findings in
that Python file remain in scope.

Build in a clean checkout. `tools/check_artifacts.py --staged` rejects archive files
outside the reviewed public set and rejects changed source bytes, unsafe paths and
symlinks. JSON package data uses explicit filenames; source archives also exclude
credential filenames. Never publish arbitrary local build directories unchecked.

## Verification record

The extraction is tested with synthetic datasets for integrity failures, immutable
outputs, safe S3 paths, authentication, request bounds, raw-file isolation, lookup
ambiguity and unapproved repairs. Real-data and browser acceptance are separate.
See docs/MIGRATION.md for the completed checks and remaining deployment validation.

## Prepared display packages

Package files are authenticated reference data, covered by serving manifest schema 2.
Startup verifies descriptor scope, source references, membership, canonical decoded
hashes, gzip expansion, and exact display geometry before readiness. Requests use
precomputed descriptor bytes and allowlisted files, never arbitrary paths or URLs.
Authentication and the dataset precondition precede 304. Encoding variants have
separate strong ETags; all package responses remain private/no-store. Authorized
server-side ingestion may retain verified artifacts with their notices and current
descriptor validation; this is not permission for shared HTTP caching. No coordinate
lookup data is cached. See [the package contract](docs/DISPLAY_PACKAGES.md).
