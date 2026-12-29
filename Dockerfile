# SPDX-License-Identifier: AGPL-3.0-only
# DirHive image: the web interface is built with Node, then served by the Python app.
# Base images can be swapped at build time; the runtime stage expects a Debian-based Python.
ARG NODE_IMAGE=node:22-alpine
ARG PYTHON_IMAGE=python:3.12-slim
# Helper programs: ffmpeg makes video thumbnails, 7zip opens 7z and RAR archives.
# Debian's 7zip cannot decode RAR: 7zip-rar adds it, from Debian's non-free section (the
# unRAR licence lets anyone use it to extract, but is not an open source licence).
# Build with --build-arg TOOLS= for a smaller image without them, or leave 7zip-rar out.
ARG TOOLS="ffmpeg 7zip 7zip-rar"

# The built pages are the same for every platform: build them natively, not under emulation.
# BuildKit sets BUILDPLATFORM. The builder of a Docker without the buildx plugin (Ubuntu's
# docker.io package) does not, and stopped here; "linux" alone means this machine there.
FROM --platform=${BUILDPLATFORM:-linux} ${NODE_IMAGE} AS web
WORKDIR /src/web
COPY web/package.json web/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY web/ ./
# Writes the built files to /src/dirhive/web, where the Python package expects them.
RUN npm run build

FROM ${PYTHON_IMAGE}
ARG TOOLS
LABEL org.opencontainers.image.title="DirHive" \
      org.opencontainers.image.description="Self-hosted file manager and indexer for servers with large local disks" \
      org.opencontainers.image.licenses="AGPL-3.0-only" \
      org.opencontainers.image.source="https://github.com/de9688/dirhive"
RUN if [ -n "$TOOLS" ]; then \
      case " $TOOLS " in *" 7zip-rar "*) \
        sed -i 's/^Components: main$/Components: main non-free/' /etc/apt/sources.list.d/debian.sources ;; \
      esac; \
      apt-get update && apt-get install -y --no-install-recommends $TOOLS && rm -rf /var/lib/apt/lists/*; \
    fi
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_ROOT_USER_ACTION=ignore \
    DIRHIVE_DATA_DIR=/data \
    DIRHIVE_ALLOWED_ROOTS=/srv:/mnt:/media
RUN groupadd --system --gid 1000 dirhive \
 && useradd --system --uid 1000 --gid dirhive --home-dir /data --no-create-home --shell /usr/sbin/nologin dirhive \
 && mkdir -m 0700 /data && chown dirhive:dirhive /data
WORKDIR /src
COPY pyproject.toml README.md LICENSE ./
COPY dirhive/ dirhive/
COPY --from=web /src/dirhive/web/ dirhive/web/
RUN pip install ".[postgres]" && cd / && rm -rf /src
COPY docker/entrypoint.sh /usr/local/bin/dirhive-entrypoint
COPY docker/healthcheck.py /usr/local/share/dirhive/healthcheck.py
WORKDIR /data
USER dirhive
VOLUME /data
EXPOSE 8000
# Generous limits so small ARM boards are not marked unhealthy (the Compose worker waits for
# this), and a check that costs little more than starting Python: see docker/healthcheck.py.
HEALTHCHECK --interval=30s --timeout=10s --start-period=60s \
  CMD ["python", "-I", "-S", "/usr/local/share/dirhive/healthcheck.py"]
ENTRYPOINT ["dirhive-entrypoint"]
CMD ["serve", "--host", "0.0.0.0", "--port", "8000"]
