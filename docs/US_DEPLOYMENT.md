# US image and staging rehearsal

The US image contains the application, the reviewed US dataset lock and one verified US release. Each image serves one country and one dataset version. The lock selects the 50-state and DC candidate as `current` and the display-enabled DC, Maryland and Virginia pilot as `previous`. Keep the previous **image ID or registry digest** as the rollback target. A dataset pin alone does not identify the serving code. [US dataset lock](../us_maps/dataset.lock.json) · [National data preparation](US_NATIONAL_DATASET.md) · [Pilot data preparation](US_PILOT_DATASET.md)

## Publish and try the national package

Run `./package.sh --country us --check` to verify the national candidate in `.local/us-national/candidate` against the current US manifest and reviewed Census source inventory. From clean, synchronized main, `./package.sh --country us` creates or verifies a `dataset-us-*` GitHub prerelease. It uploads the national ZIP and its distribution lock, verifies the anonymous download, then updates `us-distribution.lock.json` through a one-file PR and waits for CI. The command prints the **deployable commit**. Use that commit when building, since the initial release tag precedes the first distribution-lock PR.

From a checkout of that deployable commit, run:

```sh
docker build --file us_maps/Dockerfile --tag tn-maps-us:released .
export US_MAPS_API_TOKENS="$(python3 -c 'import json,secrets; print(json.dumps({"local":secrets.token_urlsafe(32)}))')"
docker run --rm --detach --name tn-maps-us-local --read-only --cap-drop=ALL \
  --security-opt=no-new-privileges -p 127.0.0.1:8011:8000 \
  -e US_MAPS_ROOT_PATH=/us -e US_MAPS_API_TOKENS tn-maps-us:released
```

Open `http://127.0.0.1:8011/us/readyz` for the dataset version or `http://127.0.0.1:8011/us/docs` for the interactive API. To make a first authenticated request from the same shell:

```sh
curl -fsS -H "Authorization: Bearer $(python3 -c 'import json,os; print(json.loads(os.environ["US_MAPS_API_TOKENS"])["local"])')" \
  http://127.0.0.1:8011/us/v1/datasets/current/summary
docker stop tn-maps-us-local
unset US_MAPS_API_TOKENS
```

The default US Docker build downloads the locked ZIP during assembly. The serving container uses the embedded verified dataset. The ZIP can also be downloaded from the GitHub release and inspected directly. It contains the catalogue, JSON inventory, attribution and DC-area GeoJSON display files under `dataset/`, plus the distribution notice and usage instructions.

## Build the two images from local releases

Use a reviewed source checkout and the national and pilot release directories. Run from the repository root with Docker Buildx. Each named build context is a single prepared release directory. The default selection is current.

```sh
docker buildx build --load --file us_maps/Dockerfile \
  --build-context us_release=.local/us-national/candidate \
  --tag tn-maps-us:m6-current .
docker buildx build --load --file us_maps/Dockerfile \
  --build-context us_release=.local/us-pilot/release-display --build-arg US_SELECTION=previous \
  --tag tn-maps-us:m6-previous .
```

The base image is pinned by digest and the Python dependencies by version. Initial dependency installation may need network access. Assembly from the prepared release directory runs with networking disabled. It verifies the reviewed manifest digest, copies the format's allowlisted files into a fresh directory, and verifies the staged copy before committing the image layer. It records the selected US pin inside the image. The ordinary build context has a US-specific file allowlist. The separate named context supplies the dataset. [US Dockerfile](../us_maps/Dockerfile) · [Assembler](../us_maps/deployment.py)

At startup the service compares the image's active record with the US lock, verifies the embedded release and loads its indexes. A rejected manifest prevents startup. The packaged service runs as UID/GID 10001 and supports a read-only filesystem. Its health check uses the public `/readyz` route. Readiness reports `country` and the loaded `dataset_version`; `/healthz` reports process liveness. Both return `Cache-Control: no-store`. Point, reach, display and summary routes require a US bearer token. [US API contract](US_PILOT_CONTRACT.md)

## Run a candidate

| Setting | Use |
|---|---|
| `US_MAPS_API_TOKENS` | Required JSON object mapping distinct US consumer names to unique random bearer tokens. Inject it through the runtime secret mechanism. |
| `US_MAPS_ALLOWED_HOSTS` | Comma-separated allowed HTTP hostnames. Defaults to loopback names. Set the US hostname when routing through a gateway. |
| `US_MAPS_ROOT_PATH` | Public US mount. Use `/us` on a shared host or leave it empty for a dedicated endpoint. |
| `US_MAPS_REQUESTS_PER_MINUTE` | Per-consumer, per-process quota. Default 120. Each consumer has a separate budget. |

For a loopback smoke test, export an ephemeral token map in the shell and pass only the variable name to Docker. The command serves the current image on local port 8011.

```sh
export US_MAPS_API_TOKENS="$(python -c 'import json,secrets; print(json.dumps({s: secrets.token_urlsafe(32) for s in ("first","second")}))')"
docker run --rm --read-only --cap-drop=ALL --security-opt=no-new-privileges \
  -p 127.0.0.1:8011:8000 -e US_MAPS_API_TOKENS tn-maps-us:m6-current
```

Applications pin the **US** version in `If-Match` and hold their US keys server-side. US circle queries can also pin `If-Circle-Revision: 1`. Canadian configuration uses its own image, lock, endpoint and consumer keys.

## Serve Canada and the US on one hostname

Set `US_MAPS_ROOT_PATH=/us` and include the shared hostname in `US_MAPS_ALLOWED_HOSTS`. Configure the HTTPS gateway to send the exact path `/us` and the subtree `/us/` to the US container, preserving the request path and Host header. Keep the existing Canadian routes on their current upstream. Both providers use their own credentials, datasets and quotas.

The US readiness URL is `/us/readyz` and interactive documentation is at `/us/docs`. Use the documented paths exactly. The US container also answers its internal `/readyz` health check. The public prefix comes from service configuration. Forwarded headers cannot select it.

Before switching traffic, read each provider's summary using its own key and version pin. Check that a Canadian key is rejected at `/us/v1/datasets/current/summary` and a US key is rejected at `/v1/datasets/current/summary`. Fetch a US display descriptor at `/us/v1/areas/us-place-5101000/display-package` and follow its returned geometry path on the same origin. Verify the decoded checksum. On rollback, route the US prefix to an image that supports the same mount or withdraw that route.

## Rehearse promotion and rollback

```sh
.venv/bin/python -m tools.check_us_staging \
  --previous-image tn-maps-us:m6-previous --current-image tn-maps-us:m6-current \
  --canada-dataset .local/remaining-boundaries-distribution-check/dataset
```

For the original milestone 5 rollback image retained on this workstation, pass
`--previous-image tn-maps-us:m5-current` in place of the rebuilt previous tag.
The checker resolves both tags to immutable local image IDs before starting.

The Canadian dataset argument is optional and accepts a local copy matching Canada's repository lock. When supplied, the checker loads that release in a separate in-process Canadian API and verifies its version before and after the US switch. The checker issues temporary keys and records only image IDs, release pins and outcomes.

1. Resolve both Docker references to immutable local IDs. Start the previous image on a disposable loopback port and wait for container health and the expected US readiness version. Route a single staging endpoint to it.
2. Exercise both US consumers against the same endpoint. Check Alexandria point assignment and the Hartford result for the selected footprint, all four 100-item pages of the Hughesville 80 km circle, and the capability appropriate to the active release. Reject anonymous requests and the Canadian test key. With a Canadian release supplied, also prove that the Canadian key works there and a US key is rejected there.
3. Start a disposable candidate with a deliberately mismatched manifest. Check that it exits on the version mismatch while the previous release still answers. Keep routing to the previous instance.
4. Start the verified candidate read-only. Check its image health, version, both consumers and five-feature gzip display checksum **before switching traffic**. Switch the same endpoint, repeat the authenticated probes and check that the old dataset pin returns 412.
5. Check the retained previous instance, route the same endpoint back to it and exercise both consumers again. Requests pinned to the newer version must receive 412. The harness then removes only its own disposable containers and listener.

For a hosted environment, the private deployment operator supplies the US registry, hostname, gateway/TLS, secret injection and traffic-switch mechanism. Promote the verified image by registry digest. Keep the previous image and its matching lock available until rollback checks pass. The local tags above identify build outputs on the current machine. The repository's US CI job builds and imports the runtime without Census data. The two-image rehearsal checks the actual release bytes and routing separately.

## Local staging evidence

For the national candidate and its retained display-enabled pilot, see the [national acceptance record](US_NATIONAL_DATASET.md#local-acceptance-and-packaging).

### Milestone 5 pilot rehearsal

On December 4, 2026 the loopback rehearsal exercised two separately built Docker images at the same endpoint. Both used the milestone 5 service code. Their embedded datasets differed, so rolling back restored the lookup-only capabilities. The following are local Docker image IDs from that run.

| Selection | Docker image ID | US dataset version |
|---|---|---|
| Current | `sha256:e9474fdcbdc805299b27ec33fb831d6182ea6ef03d40ff097a727a210bcc2c52` | `dc61ebe0d4e18077c314dc59e4a45b9084a2cd41b93111e4490ac666adae804f` |
| Previous | `sha256:35dbd11bb519629df9c76ac7f043eda6d525ce95c03e51fc83b2b989769d5651` | `5289c30eeaf1494d742719397003ec23879ec53bd5102653c72d919a0a2fdab3` |

Both US consumers passed point lookup and the four-page, 400-place reach check. Each verified the five-feature display checksum on the current release. The candidate with the wrong manifest exited, and the old endpoint continued to serve. Promotion and rollback returned the expected capabilities and rejected the other release's pin. A separate Canadian instance accepted its own temporary key before and after the US rehearsal at the same pinned Canadian version. Each provider rejected the other's key.

The harness ended by removing its test containers and loopback endpoint. The two local images remain available for another rehearsal. Hosted staging and production activation require the operator's US deployment environment.
