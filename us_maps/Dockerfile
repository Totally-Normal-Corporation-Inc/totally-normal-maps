FROM python:3.14-slim@sha256:f57c4c23b985d95deea5bc5249e2f9c8a512b4cc9d5d3fd31900cbd2f5f0a604 AS service
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /srv/maps-us
COPY requirements.lock ./
RUN python -m pip install --only-binary=:all: --no-cache-dir -r requirements.lock
COPY LICENSE NOTICE.md ./
COPY totally_normal_maps/ ./totally_normal_maps/
COPY us_maps/ ./us_maps/

# A local named us_release context overrides this stage for offline builds.
FROM service AS download
COPY us-distribution.lock.json /tmp/distribution.lock.json
RUN python -m us_maps.distribution /tmp/distribution.lock.json /tmp/distribution

FROM scratch AS us_release
COPY --from=download /tmp/distribution/dataset/ /

FROM service AS assemble
ARG US_SELECTION=current
RUN --network=none --mount=from=us_release,target=/input,ro \
    python -m us_maps.deployment assemble /input /tmp/verified --selection "$US_SELECTION" \
    && chmod -R a+rX /tmp/verified

FROM service
COPY --from=assemble /tmp/verified/ /opt/maps-us/
USER 10001:10001
EXPOSE 8000
HEALTHCHECK --interval=10s --timeout=3s --start-period=30s --retries=3 CMD ["python", "-c", "from urllib.request import urlopen; urlopen('http://127.0.0.1:8000/readyz', timeout=2).close()"]
ENTRYPOINT ["python", "-m", "us_maps.deployment", "serve", "/opt/maps-us", "--host", "0.0.0.0"]
