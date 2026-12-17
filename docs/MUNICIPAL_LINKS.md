# Municipal links and Canadian discovery

The existing photo sweep can collect municipal references without fetching
image metadata or changing boundaries. Its Canadian pass matches the seven-digit
Statistics Canada identifier to Wikidata P3012. It accepts only unambiguous
current matches and, if requested, documented one-to-one renumberings. An
area's Wikidata item is always the primary match, even if a different photo
source is used later. No matching by label, mayor name or nearby settlement.
Municipal equivalents can include statistical areas. A link is no evidence
that a place provides its own public services.

## First pass

Use an operator's local Maps development environment with [the project
installed](../README.md#start-locally), from the repository root. Supply a real
public, monitored contact URL or email. Avoid multiple concurrent sweeps.

```bash
.venv/bin/python -m totally_normal_maps.cover_sweep \
  --from-lock .local/municipal-release \
  --contact "$PUBLIC_CONTACT" --output .local/covers/ca-01 --discover-only
```

The optional `--from-lock` uses the verified public Canadian release. On first
use it downloads the pinned archive from GitHub and checks the archive and
release digests. Keep this directory for the next run with the same release.
Choose a different directory when the release changes. With an existing local
build the flag can be omitted. The source and public lock must agree. The
optional [pinned interim table](COVER_CANDIDATES.md#sweep-canadian-municipalities)
can also be supplied from the start. Avoid unverified code changes.

1. Check `links-report.json` for the release, SHA-256 and counts including
   rejected values, sites without photos, and areas with HTTP addresses.
   `inventory.json` and `unresolved-identities.json` explain gaps. Investigate
   large drops or unexpected matches before publishing. Store the report with
   the release records. A digest checks bytes, it cannot verify a website.
2. Only `area-links.json` is needed for the reference service. The other local
   files, including the raw response and caches, stay outside the service and
   source control. Keep the last good file and trusted digest together.
3. To also collect photo references, repeat the command with `--resume` in
   place of `--discover-only`. Keep the source, output directory and interim
   option unchanged. It reuses discovery and completed requests. Inspect
   `coverage.json` and `review.json`, then follow the separate
   [cover activation procedure](COVER_CANDIDATES.md#enable-read-only-access).
   Commons categories alone never select an image or grant permission.
4. For a later refresh pick a fresh output directory. Reuse the pinned dataset
   directory if unchanged. A resume preserves the old discovery results.

## Wikimedia access

- [Terms of Use](https://foundation.wikimedia.org/wiki/Policy:Terms_of_Use),
  [API guidelines](https://foundation.wikimedia.org/wiki/Policy:Wikimedia_Foundation_API_Usage_Guidelines)
  and the [robot policy](https://wikitech.wikimedia.org/wiki/Robot_policy)
  apply. Check them before scaling. The sweep sends an identifying bot
  User-Agent with a contact, requests gzip and only reads public metadata.
- Expect one narrowly scoped [query](https://www.mediawiki.org/wiki/Wikidata_Query_Service/User_Manual#Query_limits)
  for discovery. The service currently limits query execution to 60 seconds.
  On a service error wait at least 15 minutes and any longer requested delay.
  Do not loop over timeouts. Review the query or use a
  [dump](https://www.wikidata.org/wiki/Wikidata:Data_access#Data_dumps)
  for significantly larger or repeated workloads.
- Optional photo metadata uses serial batches of up to 40, at least one second
  apart, maxlag 5, a five-second pause on slow responses, bounded retries and
  backoff. A long or date-based Retry-After stops the run. Honour it before
  resuming. Do not parallelise operators or evade limits. Check the current
  [per-client limits](https://www.mediawiki.org/wiki/Wikimedia_APIs/Rate_limits)
  across Wikimedia properties. Schedule occasional refreshes and reuse snapshots.
- Wikidata [structured statements](https://www.wikidata.org/wiki/Wikidata:Licensing)
  are released under CC0. Retain the item IDs for traceability. Referenced
  sites and photos have separate terms. Check [each Commons file](https://commons.wikimedia.org/wiki/Commons:Reusing_content_outside_Wikimedia)
  for rights, author, attribution, licence and modification requirements.
  Importing an OSM relation identifier does not import OSM geometry or tags.

## Serve and refresh

Use the Maps hosting environment's normal release process. Supply the approved
file as a read-only mounted file or separate build asset outside the checked
geography bundle. The standard image does not include local exports. Set
`MAPS_AREA_LINKS` to its absolute container path and `MAPS_AREA_LINKS_SHA256`
to the trusted 64-character digest in the report. Restart the service with the
same geography version. This works independently of the cover catalogue.
The US service can receive a separately prepared matching release using
`US_MAPS_AREA_LINKS` and `US_MAPS_AREA_LINKS_SHA256`. Use active `place` IDs
for the US service and active `municipality` IDs for Canada. Only Canadian
discovery is automated. Restore the prior pair and restart to roll back. Removing both
settings disables delivery. Previously copied records need a consumer refresh.

- Use authenticated GET or HEAD on `/v1/area-links?offset=0`. Send the quoted
  dataset version as If-Match. Success returns `dataset_version`, `revision`
  (full catalogue SHA-256), `offset`, `total` and `items`. Page size is 200
  or the remaining count. Maximum encoded page size is 512 KiB.
- Each item contains `area_id`, `wikidata`, and the arrays `websites` (P856),
  `commons_categories` (P373) and `osm_relations` (P402, decimal strings).
  Multiple languages and empty lists are valid. All links are suggestions.
  No server-side fetch or ownership verification occurs.
- Page zero has ETag `"<revision>-0"`. Send it as If-None-Match on a later
  refresh for the same dataset. A 304 can reuse the whole previously completed
  catalogue. Otherwise request offsets 200, 400 and so on until total is reached.
  Require a single dataset version, revision and total across every page.
  Activate only the complete set. A version mismatch gives 412, an invalid
  offset 422, absent configuration 404 and a bad file 503. Other map endpoints
  stay available. Use the authenticated endpoint to check optional data health.
