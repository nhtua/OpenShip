FROM python:3.11-slim AS runtime
WORKDIR /app
# The runtime identity is created while /app is still empty, so the ownership it
# needs is a plain (non-recursive) chown of empty directories. Doing it after the
# dependency layer instead would walk /app's ~12k files and force overlayfs to
# copy the whole tree up into a second layer: the current shape builds a 597 MB
# image from a 303 MB tree.
RUN groupadd --gid 1000 openship \
    && useradd --uid 1000 --gid 1000 --create-home --shell /usr/sbin/nologin openship \
    && mkdir -p /var/lib/openship/artifacts \
    && chown 1000:1000 /app /home/openship /var/lib/openship /var/lib/openship/artifacts
# HOME must exist before the first uv run below, which writes its package cache.
ENV HOME=/home/openship
COPY pyproject.toml uv.lock ./
RUN pip install --no-cache-dir uv==0.12.10
# uv writes the virtualenv into /app/.venv and resolves it again at `uv run` time,
# so the layer that creates it runs as the runtime UID: the tree is owned by 1000
# from creation rather than re-owned afterwards.
USER 1000:1000
RUN uv sync --frozen --no-dev
USER 0:0
ARG TARGETARCH
RUN apt-get update \
    && apt-get install --no-install-recommends -y ca-certificates curl \
    && case "${TARGETARCH}" in \
         amd64) rayloc_asset="rayloc-2026.11.7-x86_64-unknown-linux-musl.tar.gz"; \
                rayloc_sha="31f83e7ad5809f24c5876973101dbb4899284c51844353b5f8283bcb9aaa7a76" ;; \
         arm64) rayloc_asset="rayloc-2026.11.7-aarch64-unknown-linux-musl.tar.gz"; \
                rayloc_sha="72859ce6dad85e2dc882e244e08ac3a3375284f3a8696896637ac20dbdccae8c" ;; \
         *) echo "unsupported Rayloc target architecture: ${TARGETARCH}" >&2; exit 1 ;; \
       esac \
    && curl --fail --location --silent --show-error \
         "https://github.com/nhtua/rayloc/releases/download/v2026.11.7/${rayloc_asset}" \
         --output /tmp/rayloc.tar.gz \
    && echo "${rayloc_sha}  /tmp/rayloc.tar.gz" | sha256sum --check --status \
    && tar -xzf /tmp/rayloc.tar.gz -C /tmp \
    && install -o root -g root -m 0755 \
         "/tmp/${rayloc_asset%.tar.gz}/rayloc" /usr/local/bin/rayloc \
    && rayloc --version | grep -Fx "rayloc 2026.11.7" \
    && rm -rf /tmp/rayloc.tar.gz "/tmp/${rayloc_asset%.tar.gz}" \
    && apt-get purge -y --auto-remove curl \
    && rm -rf /var/lib/apt/lists/*
COPY --chown=1000:1000 src/ src/
COPY --chown=1000:1000 alembic/ alembic/
COPY --chown=1000:1000 alembic.ini .

# Source-mounted Compose development needs the same locked runtime packages plus
# watchmedo and the rest of the repository's development dependency group. It runs
# as the runtime UID so those additions land owned by 1000 like the rest of /app.
FROM runtime AS development
USER 1000:1000
RUN uv sync --frozen --all-groups

FROM runtime AS production
USER 1000:1000
# Default to API server
CMD ["uv", "run", "uvicorn", "src.openship.main:app", "--host", "0.0.0.0", "--port", "8000"]
