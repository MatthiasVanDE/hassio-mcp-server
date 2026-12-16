# Built by CI and published to GHCR for both architectures; the Supervisor pulls it
# rather than building anything, which is the difference between an install that takes
# seconds and one that compiles for minutes on a Raspberry Pi. It still builds by hand
# -- `docker build ./ha_mcp_server` -- which is how you check what is in it.
#
# A plain `FROM`, not BUILD_FROM with a build.yaml: that legacy builder was retired
# in Supervisor 2026.04. Because the upstream Python image is published as a
# multi-architecture manifest, one `FROM` covers both aarch64 and amd64 without a
# build matrix. Debian slim rather than Alpine, so pip installs a normal manylinux
# wheel instead of compiling one on a Raspberry Pi.
FROM python:3.15-slim

# websockets is the main dependency: the REST API is reached with urllib from the
# standard library, but Home Assistant's WebSocket API is not. That API is exactly
# what is needed for everything the web interface can do and REST cannot offer:
# registries, integrations, dashboards, backups.
#
# pyyaml checks a YAML file before ha_file writes it, and parses secrets.yaml so its
# values can be masked. Nothing is ever loaded with it beyond that check.
#
# tzdata gives zoneinfo its database, so the time zone Home Assistant reports can
# actually be resolved; the slim image ships without it.
#
# All three are pinned in requirements.txt, so the image published under a version
# tag is the same code for everyone who installs it -- including anyone who builds it
# themselves months later. Dependabot raises them there.
COPY requirements.txt /requirements.txt
RUN pip install --no-cache-dir -r /requirements.txt

COPY server.py /server.py

# MALLOC_ARENA_MAX: the server answers every request on a new thread, and glibc gives
# threads their own malloc arenas. Each one keeps the memory a large answer needed long
# after it is freed, so the add-on's footprint ratchets up to several arenas' worth --
# on a 2 GB Raspberry Pi that is memory Home Assistant itself is short of. Two arenas
# cap that retention; an MCP client sends few requests at once, so sharing them costs
# no waiting worth measuring.
ENV PYTHONUNBUFFERED=1 \
    MALLOC_ARENA_MAX=2

# Labels the Supervisor and the add-on store read back.
# Overridden by CI with the version from config.yaml; the default keeps a hand-built
# image honest about what it is.
ARG BUILD_VERSION="dev"
LABEL \
  io.hass.name="MCP Server (Home Assistant API)" \
  io.hass.description="Expose the full Home Assistant REST, WebSocket and Supervisor API as MCP tools" \
  io.hass.type="addon" \
  io.hass.version="${BUILD_VERSION}" \
  org.opencontainers.image.source="https://github.com/MatthiasVanDE/hassio-mcp-server" \
  org.opencontainers.image.licenses="MIT"

EXPOSE 8099

# This is what restarts the add-on when it stops answering, replacing the obsolete
# add-on `watchdog` option. That is the difference between "it runs" and "it is in
# production".
#
# Every check starts a whole Python interpreter (about 23 MB and 0.3 s of CPU on a
# Raspberry Pi 4), so it runs every two minutes rather than every thirty seconds: a
# hung server is still restarted within about six minutes, at a quarter of the cost.
#
# Exec form, like CMD below: no shell between Docker and python3, and what hadolint
# (DL3025) asks for since 2.15.
HEALTHCHECK --interval=2m --timeout=5s --start-period=10s --retries=3 \
  CMD ["python3", "-c", "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8099/health', timeout=4).status == 200 else 1)"]

CMD ["python3", "/server.py"]
